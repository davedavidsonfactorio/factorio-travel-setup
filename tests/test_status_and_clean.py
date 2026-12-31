"""Workbench integration tests for status and clean."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _wb_test_helpers import (
    NL,
    REAL_GIT,
    REPO,
    _ec,
    _env,
    _fast_no_orca,
    _g,
    _gac,
    _init_bare,
    _inproc_env,
    _lbin,
    _load_script,
    _push_seed,
    _run_ok,
    _run_t,
    _setup_repo_cfg,
    _stub,
    _valid_png,
)

pytestmark = pytest.mark.usefixtures("_isolate_in_process_tools")


def test_wt_worktree_lifecycle_and_wb_status(tmp_path: Path, clone_installed_home):
    env = _env(tmp_path)
    clone_installed_home(tmp_path)
    wt = str(tmp_path / ".local" / "bin" / "wt")

    repo = tmp_path / "code" / "demo-mod"
    repo.mkdir(parents=True)
    subprocess.run(["git", "-C", str(repo), "init", "-q", "-b", "main"], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "config", "user.email", "t@example.com"], env=env, check=True
    )
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "T"], env=env, check=True)
    (repo / "README.md").write_text("hi" + NL, encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "README.md"], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], env=env, check=True)

    c = subprocess.run(
        [wt, "create", str(repo), "add-forge"], env=env, capture_output=True, text=True
    )
    assert c.returncode == 0, c.stderr
    wt_dir = Path(c.stdout.strip())
    assert wt_dir.is_dir()

    p = subprocess.run([wt, "path", "add-forge"], env=env, capture_output=True, text=True)
    assert p.stdout.strip() == str(wt_dir)

    (wt_dir / "dirty.txt").write_text("wip" + NL, encoding="utf-8")
    subprocess.run(
        [wt, "set", "add-forge", "--comment", "tests green"],
        env=env,
        check=True,
        capture_output=True,
    )
    ls = subprocess.run([wt, "list"], env=env, capture_output=True, text=True)
    assert "tests green" in ls.stdout and "1 dirty" in ls.stdout

    # wb-status runs cleanly and shows worktree + vault
    st = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert st.returncode == 0, st.stderr
    assert "add-forge" in st.stdout
    assert "## Vault" in st.stdout

    rm = subprocess.run(
        [wt, "rm", "add-forge", "--force", "-d"], env=env, capture_output=True, text=True
    )
    assert rm.returncode == 0, rm.stderr
    assert not wt_dir.exists()


def test_wb_clean_cargo_targets_and_lock_safety(tmp_path: Path):
    import fcntl
    import time as _time

    sys.path.insert(0, str(REPO / "lib"))
    import wbclean

    # Tagged non-Cargo target containing a.o and draft.notes is NEVER disposable!
    non_cargo_dir = tmp_path / "non-cargo-tagged"
    (non_cargo_dir / "target").mkdir(parents=True)
    (non_cargo_dir / "target" / "CACHEDIR.TAG").write_text(
        "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8"
    )
    (non_cargo_dir / "target" / "a.o").write_bytes(b"obj")
    (non_cargo_dir / "target" / "draft.notes").write_text("precious\n", encoding="utf-8")
    assert wbclean._is_disposable_ignored(non_cargo_dir, "target/") is False

    now = _time.time()
    old_ts = now - 5 * 86400.0
    very_old_ts = now - 20 * 86400.0
    fresh_ts = now - 3600.0

    def _set_tree_mtime(root: Path, ts: float) -> None:
        for cur, dirs, files in os.walk(root, topdown=False, followlinks=False):
            for fn in files:
                fp = os.path.join(cur, fn)
                if not os.path.islink(fp):
                    os.utime(fp, (ts, ts))
            for dn in dirs:
                dp = os.path.join(cur, dn)
                if not os.path.islink(dp):
                    os.utime(dp, (ts, ts))
        os.utime(root, (ts, ts))

    # Repo 1: Cargo 1.100+ layout + classic deps + incremental + dead-PID temp dotfile + symlink escape attempt
    repo1 = tmp_path / "code" / "active-game"
    t1 = repo1 / "target"
    (t1 / "CACHEDIR.TAG").parent.mkdir(parents=True)
    (repo1 / "Cargo.toml").write_text("[package]\nname='g'\n", encoding="utf-8")
    (t1 / "CACHEDIR.TAG").write_text(wbclean.CACHEDIR_TAG_PREFIX + "\n", encoding="utf-8")

    h_keep = t1 / "debug" / "build" / "game" / "1111111111111111" / "out"
    h_stale = t1 / "debug" / "build" / "game" / "2222222222222222" / "out"
    h_keep.mkdir(parents=True)
    h_stale.mkdir(parents=True)
    keep_bin = h_keep / "game-1111111111111111"
    keep_bin.write_bytes(b"A" * 4096)
    orphan_dead = h_keep / ".game.99999999"
    orphan_dead.write_bytes(b"B" * 8192)
    orphan_live = h_keep / f".game.{os.getpid()}"
    orphan_live.write_bytes(b"C" * 2048)
    stale_bin = h_stale / "game-2222222222222222"
    stale_bin.write_bytes(b"D" * 16384)

    deps = t1 / "debug" / "deps"
    deps.mkdir(parents=True)
    dep_new = deps / "libfoo-aaaaaaaaaaaaaaaa.rlib"
    dep_old = deps / "libfoo-bbbbbbbbbbbbbbbb.rlib"
    dep_new.write_bytes(b"E" * 1024)
    dep_old.write_bytes(b"F" * 4096)

    inc_new = t1 / "debug" / "incremental" / "game-aaaaaaaaaaaa"
    inc_old = t1 / "debug" / "incremental" / "game-bbbbbbbbbbbb"
    inc_unknown = t1 / "debug" / "incremental" / "custom-notes"
    inc_new.mkdir(parents=True)
    inc_old.mkdir(parents=True)
    inc_unknown.mkdir(parents=True)
    (inc_new / "s.bin").write_bytes(b"G" * 1024)
    (inc_old / "s.bin").write_bytes(b"H" * 4096)
    (inc_unknown / "keep.txt").write_text("keep\n", encoding="utf-8")

    outside_dir = tmp_path / "outside-secret"
    outside_dir.mkdir()
    (outside_dir / "precious.txt").write_text("do not delete\n", encoding="utf-8")
    (t1 / "debug" / "incremental" / "escape-cccccccccccc").symlink_to(outside_dir)

    _set_tree_mtime(t1, fresh_ts)
    _set_tree_mtime(h_stale.parent, old_ts)
    os.utime(orphan_dead, (old_ts, old_ts))
    os.utime(dep_old, (old_ts, old_ts))
    _set_tree_mtime(inc_old, old_ts)
    _set_tree_mtime(inc_unknown, old_ts)
    _set_tree_mtime(outside_dir, old_ts)

    # Repo 2: Completely idle for 20 days with valid CACHEDIR.TAG and BOTH root + nested lockfiles
    repo2 = tmp_path / "code" / "old-proto"
    t2 = repo2 / "target"
    (t2 / "debug").mkdir(parents=True)
    (repo2 / "Cargo.toml").write_text("[package]\nname='old'\n", encoding="utf-8")
    (t2 / "CACHEDIR.TAG").write_text(wbclean.CACHEDIR_TAG_PREFIX + "\n", encoding="utf-8")
    (t2 / ".cargo-lock").write_text("", encoding="utf-8")
    nested_lock = t2 / "debug" / ".cargo-build-lock"
    nested_lock.write_text("", encoding="utf-8")
    nested_lock_ino = nested_lock.lstat().st_ino
    (t2 / "debug" / "oldbin").write_bytes(b"Z" * 32768)
    _set_tree_mtime(t2, very_old_ts)

    # Repo 3: Locked by active cargo build -> must be skipped completely
    repo3 = tmp_path / "code" / "building-now"
    t3 = repo3 / "target"
    (t3 / "debug").mkdir(parents=True)
    (repo3 / "Cargo.toml").write_text("[package]\nname='busy'\n", encoding="utf-8")
    (t3 / "CACHEDIR.TAG").write_text(wbclean.CACHEDIR_TAG_PREFIX + "\n", encoding="utf-8")
    lockf = t3 / ".cargo-lock"
    lockf.write_text("", encoding="utf-8")
    old_busy = t3 / "debug" / "busybin"
    old_busy.write_bytes(b"Y" * 16384)
    _set_tree_mtime(t3, very_old_ts)

    # Repo 4: No CACHEDIR.TAG -> ambiguous non-Cargo target/, must NOT be discovered or touched
    repo4 = tmp_path / "code" / "non-cargo-target"
    t4 = repo4 / "target"
    t4.mkdir(parents=True)
    (repo4 / "Cargo.toml").write_text("[package]\nname='no-tag'\n", encoding="utf-8")
    (t4 / "asset.bin").write_bytes(b"Q" * 8192)
    _set_tree_mtime(t4, very_old_ts)

    targets = wbclean.discover_cargo_targets(tmp_path / "code", tmp_path / "orca" / "workspaces")
    assert {t.resolve() for t in targets} == {t1.resolve(), t2.resolve(), t3.resolve()}

    fd = os.open(str(lockf), os.O_RDWR)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        dry = wbclean.clean_cargo_targets(
            targets,
            artifact_max_age_days=3,
            target_max_age_days=14,
            recent_busy_seconds=60,
            dry_run=True,
            now=now,
        )
        assert dry["freed_bytes"] >= 8192 + 16384 + 4096 + 4096 + 32768
        assert str(t3) in dry["skipped_busy"]
        assert orphan_dead.exists() and (t2 / "debug").exists()

        res = wbclean.clean_cargo_targets(
            targets,
            artifact_max_age_days=3,
            target_max_age_days=14,
            recent_busy_seconds=60,
            dry_run=False,
            now=now,
        )
        assert not res["errors"], res["errors"]
        assert not orphan_dead.exists()
        assert orphan_live.exists()
        assert keep_bin.exists()
        assert not h_stale.parent.exists()
        assert dep_new.exists() and not dep_old.exists()
        assert inc_new.exists() and not inc_old.exists()
        assert (inc_unknown / "keep.txt").exists()
        assert (outside_dir / "precious.txt").exists()
        assert (
            not (t2 / "debug" / "oldbin").exists()
            and (t2 / "CACHEDIR.TAG").exists()
            and (t2 / ".cargo-lock").exists()
        )
        assert nested_lock.exists() and nested_lock.lstat().st_ino == nested_lock_ino
        assert t3.exists() and old_busy.exists()
        assert (t4 / "asset.bin").exists()
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def test_wb_clean_orca_worktrees_and_cli_and_systemd(tmp_path: Path):
    import time as _time

    # Create a real git repo with 5 worktrees: merged+old, merged+recent, dirty, ignored(.env), unmerged
    repo = tmp_path / "code" / "demo"
    repo.mkdir(parents=True)
    fake_tmp = tmp_path / "fake-tmp"
    fake_tmp.mkdir()
    env = _env(
        tmp_path,
        {
            "GIT_AUTHOR_NAME": "T",
            "GIT_AUTHOR_EMAIL": "t@e",
            "GIT_COMMITTER_NAME": "T",
            "GIT_COMMITTER_EMAIL": "t@e",
            "WB_CLEAN_TMP_DIR": str(fake_tmp),
        },
    )
    subprocess.run(
        ["git", "init", "-b", "main", str(repo)], env=env, check=True, capture_output=True
    )
    (repo / ".gitignore").write_text(".env\ntarget/\n", encoding="utf-8")
    (repo / "Cargo.toml").write_text("[package]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(repo), "commit", "-m", "init"], env=env, check=True, capture_output=True
    )

    ws_root = tmp_path / "orca" / "workspaces" / "demo"
    ws_root.mkdir(parents=True)
    wt_old = ws_root / "merged-old"
    wt_masked_main = ws_root / "merged-masked"
    wt_recent = ws_root / "merged-recent"
    wt_dirty = ws_root / "merged-dirty"
    wt_env = ws_root / "merged-has-env"
    wt_unmerged = ws_root / "unmerged-work"
    for p, br in (
        (wt_old, "b-old"),
        (wt_masked_main, "b-masked-main"),
        (wt_recent, "b-recent"),
        (wt_dirty, "b-dirty"),
        (wt_env, "b-env"),
        (wt_unmerged, "b-unmerged"),
    ):
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-b", br, str(p), "main"],
            env=env,
            check=True,
            capture_output=True,
        )
    subprocess.run(["git", "-C", str(wt_masked_main), "update-index", "--assume-unchanged", "a.txt"], env=env, check=True)
    (wt_masked_main / "a.txt").write_text("hidden main-merged edit\n", encoding="utf-8")
    # Verified Cargo target/ (with CACHEDIR.TAG) in wt_old is disposable; non-disposable ignored .env in wt_env blocks removal
    (wt_old / "target" / "debug" / "deps").mkdir(parents=True)
    (wt_old / "target" / "CACHEDIR.TAG").write_text(
        "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8"
    )
    (wt_old / "target" / "debug" / "deps" / "a.o").write_bytes(b"X" * 1024)
    (wt_dirty / "untracked.txt").write_text("keep me\n", encoding="utf-8")
    (wt_env / ".env").write_text("SECRET=1\n", encoding="utf-8")
    (wt_unmerged / "feat.txt").write_text("wip\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_unmerged), "add", "."], env=env, check=True)
    subprocess.run(
        ["git", "-C", str(wt_unmerged), "commit", "-m", "wip"],
        env=env,
        check=True,
        capture_output=True,
    )

    now = _time.time()
    old_ts = now - 48 * 3600.0
    rec_ts = now - 1800.0
    os.utime(wt_old, (old_ts, old_ts))
    os.utime(wt_old / "target", (old_ts, old_ts))
    os.utime(wt_old / "target" / "CACHEDIR.TAG", (old_ts, old_ts))
    os.utime(wt_old / "target" / "debug", (old_ts, old_ts))
    os.utime(wt_old / "target" / "debug" / "deps", (old_ts, old_ts))
    os.utime(wt_old / "target" / "debug" / "deps" / "a.o", (old_ts, old_ts))
    os.utime(wt_masked_main, (old_ts, old_ts))
    os.utime(wt_recent, (rec_ts, rec_ts))

    rm_log = tmp_path / "orca-rm.log"
    orca_stub = tmp_path / "bin" / "orca"
    wt_payload = [
        {
            "id": f"r::{wt_old}",
            "path": str(wt_old),
            "displayName": "merged-old",
            "hostId": "local",
            "isMainWorktree": False,
            "isPinned": False,
            "isActive": False,
            "lastActivityAt": int(old_ts * 1000),
            "createdAt": int(old_ts * 1000),
        },
        {
            "id": f"r::{wt_masked_main}",
            "path": str(wt_masked_main),
            "displayName": "merged-masked",
            "hostId": "local",
            "isMainWorktree": False,
            "isPinned": False,
            "isActive": False,
            "lastActivityAt": int(old_ts * 1000),
            "createdAt": int(old_ts * 1000),
        },
        {
            "id": f"r::{wt_recent}",
            "path": str(wt_recent),
            "displayName": "merged-recent",
            "hostId": "local",
            "isMainWorktree": False,
            "isPinned": False,
            "isActive": False,
            "lastActivityAt": int(rec_ts * 1000),
            "createdAt": int(old_ts * 1000),
        },
        {
            "id": f"r::{wt_dirty}",
            "path": str(wt_dirty),
            "displayName": "merged-dirty",
            "hostId": "local",
            "isMainWorktree": False,
            "isPinned": False,
            "isActive": False,
            "lastActivityAt": int(old_ts * 1000),
            "createdAt": int(old_ts * 1000),
        },
        {
            "id": f"r::{wt_env}",
            "path": str(wt_env),
            "displayName": "merged-has-env",
            "hostId": "local",
            "isMainWorktree": False,
            "isPinned": False,
            "isActive": False,
            "lastActivityAt": int(old_ts * 1000),
            "createdAt": int(old_ts * 1000),
        },
        {
            "id": f"r::{wt_unmerged}",
            "path": str(wt_unmerged),
            "displayName": "unmerged-work",
            "hostId": "local",
            "isMainWorktree": False,
            "isPinned": False,
            "isActive": False,
            "lastActivityAt": int(old_ts * 1000),
            "createdAt": int(old_ts * 1000),
        },
    ]
    _stub(
        orca_stub,
        NL.join(
            [
                "#!/usr/bin/env python3",
                "import json, os, sys",
                "args = sys.argv[1:]",
                "if args == ['--help']:",
                "    print('orca worktree agent-context')",
                "    sys.exit(0)",
                f"wts = json.loads({json.dumps(json.dumps(wt_payload))})",
                "if args[:2] == ['worktree', 'list']:",
                "    print(json.dumps({'ok': True, 'result': {'worktrees': wts}}))",
                "elif args[:2] == ['worktree', 'ps']:",
                "    if os.environ.get('ORCA_PS_FAIL') == '1': sys.exit(1)",
                "    print(json.dumps({'ok': True, 'result': {'worktrees': [{'path': w['path'], 'liveTerminalCount': 0, 'agents': []} for w in wts]}}))",
                "elif args[:2] == ['worktree', 'rm']:",
                f"    with open({str(rm_log)!r}, 'a') as f: f.write(' '.join(args) + '\\n')",
                "    print(json.dumps({'ok': True, 'result': {'removed': True}}))",
                "else:",
                "    sys.exit(1)",
                "",
            ]
        ),
    )

    sys.path.insert(0, str(REPO / "lib"))
    import wbclean

    # Tagged non-Cargo target containing a.o and draft.notes is NEVER disposable!
    non_cargo_dir = tmp_path / "non-cargo-tagged"
    (non_cargo_dir / "target").mkdir(parents=True)
    (non_cargo_dir / "target" / "CACHEDIR.TAG").write_text(
        "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8"
    )
    (non_cargo_dir / "target" / "a.o").write_bytes(b"obj")
    (non_cargo_dir / "target" / "draft.notes").write_text("precious\n", encoding="utf-8")
    assert wbclean._is_disposable_ignored(non_cargo_dir, "target/") is False

    # Fail closed when `orca worktree ps` fails
    os.environ["ORCA_PS_FAIL"] = "1"
    try:
        res_fail = wbclean.clean_orca_worktrees(
            orca_bin=str(orca_stub), min_age_hours=24.0, dry_run=False, now=now
        )
        assert not res_fail["removed"] and res_fail["errors"]
    finally:
        os.environ.pop("ORCA_PS_FAIL", None)

    res_auto_main = wbclean.clean_orca_worktrees(
        orca_bin=str(orca_stub), min_age_hours=24.0, auto_mode=True, dry_run=True, now=now
    )
    assert "merged-masked" not in [r["name"] for r in res_auto_main["removed"]]

    res = wbclean.clean_orca_worktrees(
        orca_bin=str(orca_stub), min_age_hours=24.0, dry_run=False, now=now
    )
    assert [r["name"] for r in res["removed"]] == ["merged-old"], res
    reasons = {s["name"]: s["reason"] for s in res["skipped"]}
    assert reasons["merged-masked"] == "dirty/ignored-files"
    assert reasons["merged-recent"] == "recent"
    assert reasons["merged-dirty"] == "dirty/ignored-files"
    assert reasons["merged-has-env"] == "dirty/ignored-files"
    assert reasons["unmerged-work"].startswith("unmerged")
    rm_calls = rm_log.read_text(encoding="utf-8")
    assert "--delete-branch" in rm_calls and "--force" not in rm_calls

    # Isolated tmp_dir cleanup: deletes stale .log file, NEVER deletes directories
    stale_log = fake_tmp / "factorio-run-old.log"
    stale_log.write_text("old log\n", encoding="utf-8")
    stale_dir = fake_tmp / "factorio-run-sandbox"
    stale_dir.mkdir()
    (stale_dir / "keep.txt").write_text("keep\n", encoding="utf-8")
    os.utime(stale_log, (old_ts, old_ts))
    os.utime(stale_dir, (old_ts, old_ts))

    # End-to-end install --systemd (with stub systemctl) installs & uninstalls wb-clean + vault-backup units
    sys_log = tmp_path / "systemctl.log"
    _stub(
        tmp_path / ".local" / "bin" / "systemctl",
        f"#!/usr/bin/env python3\nimport sys\nopen({str(sys_log)!r}, 'a').write(' '.join(sys.argv[1:]) + '\\n')\n",
    )
    r_inst = subprocess.run(
        [str(REPO / "install.sh"), "--systemd"], env=env, capture_output=True, text=True
    )
    assert r_inst.returncode == 0, r_inst.stdout + r_inst.stderr
    sd = tmp_path / ".config" / "systemd" / "user"
    for unit in (
        "vault-backup.service",
        "vault-backup.timer",
        "wb-clean.service",
        "wb-clean.timer",
    ):
        assert (sd / unit).is_file(), f"missing systemd unit {unit}"
    assert "OnUnitActiveSec=1h" in (sd / "wb-clean.timer").read_text(encoding="utf-8")
    assert "wb-clean.timer" in sys_log.read_text(encoding="utf-8")

    r_cli = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-clean"), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_cli.returncode == 0, r_cli.stderr
    payload = json.loads(r_cli.stdout)
    assert "summary" in payload and "disk_used_pct" in payload["summary"]
    assert not stale_log.exists()
    assert (stale_dir / "keep.txt").exists()

    r_st = subprocess.run(
        [str(tmp_path / ".local" / "bin" / "wb-status")], env=env, capture_output=True, text=True
    )
    assert r_st.returncode == 0, r_st.stderr
    assert "## Disk & Cleanup" in r_st.stdout and "last manual run" in r_st.stdout, r_st.stdout

    # Uninstall removes both timers cleanly
    r_un = subprocess.run(
        [str(REPO / "install.sh"), "uninstall"], env=env, capture_output=True, text=True
    )
    assert r_un.returncode == 0, r_un.stdout + r_un.stderr
    for unit in (
        "vault-backup.service",
        "vault-backup.timer",
        "wb-clean.service",
        "wb-clean.timer",
    ):
        assert not (sd / unit).exists(), f"unit {unit} left behind after uninstall"

    # AGENTS.md has the merged worktree cleanup rule
    agents_md = (REPO / "AGENTS.md").read_text(encoding="utf-8")
    assert "wb-clean" in agents_md and "wb-rm-worktree" in agents_md


def test_w4_orca_path_guard_wb_rm_worktree_and_wb_archive_lab(tmp_path, clone_installed_home):
    c = tmp_path
    import hashlib

    A = _env(c)
    clone_installed_home(tmp_path)
    g = _lbin(c, "wb-rm-worktree")
    f = _lbin(c, "wb-archive-lab")
    l = _lbin(c, "wt")
    y = _lbin(c, "wb-status")
    z = str(c / ".local/share/factorio-workbench/hooks" / "helper-hint.sh")
    assert Path(g).is_file()
    assert Path(f).is_file()
    B = c / "early-bin"
    C = c / "late-bin"
    B.mkdir()
    C.mkdir()
    _stub(B / "orca", "#!/bin/sh\necho 'GNOME Orca screen reader 46.0'\n")
    _stub(
        C / "orca-ide",
        '#!/bin/sh\nif [ "$1" = --help ]; then echo \'orca worktree agent-context\'; elif [ "$1" = --version ]; then echo \'1.4.312\'; else echo \'{"ok":true,"result":{"worktrees":[]}}\'; fi\n',
    )
    m = dict(A, PATH=f"{B}:{C}:{A['PATH']}")
    n = _run_t([str(REPO / "install.sh"), "check"], m)
    assert "[WARN] orca" in n.stdout and "screen reader" in n.stdout.lower()
    o = _run_t([y], m)
    assert "screen reader" in o.stdout.lower() or "orca:WARN" in o.stdout
    ar = _run_t(
        [z],
        A,
        input=json.dumps(
            {
                "session_id": "w4-h1",
                "tool_name": "Bash",
                "tool_input": {"command": "orca worktree rm --worktree id:abc --delete-branch"},
            }
        ),
    )
    assert "wb-rm-worktree" in json.loads(ar.stdout)["hookSpecificOutput"]["additionalContext"]
    d = c / "code" / "skyfoundry"
    d.mkdir(parents=True)
    _g("git", str(d), A, "init", "-q", "-b", "main")
    _g("git", str(d), A, "config", "user.email", "t@e.c")
    _g("git", str(d), A, "config", "user.name", "T")
    (d / ".gitignore").write_text("/dist/\n/release/\n")
    (d / "main.rs").write_text("fn main() {}\n")
    _g("git", str(d), A, "add", ".")
    _g("git", str(d), A, "commit", "-q", "-m", "init")
    am = _run_ok([l, "create", str(d), "pkg-build"], A, capture_output=True, text=True)
    e = Path(am.stdout.strip())
    assert e.is_dir()
    h = b"LINUX64_RELEASE_TAR_GZ_PAYLOAD_V1"
    ab = hashlib.sha256(h).hexdigest()
    (e / "dist").mkdir()
    (e / "dist" / "Skyfoundry-linux64.tar.gz").write_bytes(h)
    j = _run_t([g, "pkg-build", "--delete-branch"], A)
    assert j.returncode != 0
    assert "Skyfoundry-linux64.tar.gz" in j.stderr + j.stdout
    assert e.is_dir()
    _t = e / "backup"
    at = _run_t([g, "pkg-build", "--preserve-dist", str(_t)], A)
    assert at.returncode != 0 and e.is_dir()
    p = c / "sym-into-wt"
    p.symlink_to(e)
    _y = _run_t([g, "pkg-build", "--preserve-dist", str(p / "saved")], A)
    assert _y.returncode != 0 and e.is_dir()
    i = c / "preserve-conflict"
    (i / "dist").mkdir(parents=True)
    (i / "dist" / "Skyfoundry-linux64.tar.gz").write_bytes(b"OLDER_DIFFERENT_BUILD")
    af = _run_t([g, "pkg-build", "--preserve-dist", str(i)], A)
    assert af.returncode != 0 and e.is_dir()
    assert (i / "dist" / "Skyfoundry-linux64.tar.gz").read_bytes() == b"OLDER_DIFFERENT_BUILD"
    (d / "dist").mkdir()
    (d / "dist" / "Skyfoundry-linux64.tar.gz").write_bytes(b"STALE_PRIMARY_DIST")
    ag = _run_t([g, "pkg-build"], A)
    assert ag.returncode != 0 and e.is_dir()
    q = c / "preserved-artifacts"
    ah = _run_t([g, "pkg-build", "--preserve-dist", str(q), "--delete-branch"], A)
    assert ah.returncode == 0
    assert not e.exists()
    r = q / "dist" / "Skyfoundry-linux64.tar.gz"
    assert r.is_file() and hashlib.sha256(r.read_bytes()).hexdigest() == ab
    ai = _run_ok([l, "create", str(d), "pkg-same"], A, capture_output=True, text=True)
    k = Path(ai.stdout.strip())
    (d / "dist" / "Skyfoundry-linux64.tar.gz").write_bytes(h)
    (k / "dist").mkdir()
    (k / "dist" / "Skyfoundry-linux64.tar.gz").write_bytes(h)
    aj = _run_t([g, "pkg-same", "--delete-branch"], A)
    assert aj.returncode == 0
    assert not k.exists()
    a = c / "ashbreak-lab"
    a.mkdir()
    (a / "ProductionSpec.md").write_text("# Spec\nLuma 19/75/167\n")
    (a / "boards").mkdir()
    (a / "boards" / "07-crossing.png").write_bytes(_valid_png())
    (a / "target" / "debug").mkdir(parents=True)
    (a / "target" / "debug" / "huge.rlib").write_bytes(b"X" * 4096)
    (a / ".venv" / "bin").mkdir(parents=True)
    (a / ".venv" / "bin" / "python").write_text("venv")
    (a / "__pycache__").mkdir()
    (a / "__pycache__" / "x.pyc").write_bytes(b"pyc")
    (a / "raw.exr").write_bytes(b"EXR_FLOAT_BUFFER")
    (a / "depth.npy").write_bytes(b"NUMPY_ARRAY")
    (a / "scene.blend1").write_bytes(b"BLEND_BACKUP")
    (a / "scratch.tmp").write_bytes(b"TMP")
    _r = c / "vault/Plans"
    s = c / "outside-vault"
    b = _r / "2026-12-26-ashbreak-lab"
    an = _run_t([f, str(a), str(s)], A)
    assert an.returncode != 0 and (not s.exists())
    t = a / ".env"
    t.write_text("FOO=bar\n")
    ao = _run_t([f, str(a), str(b)], A)
    assert ao.returncode != 0 and (not b.exists())
    t.unlink()
    u = a / "boards" / "escape.png"
    u.symlink_to(a / "ProductionSpec.md")
    _w = _run_t([f, str(a), str(b)], A)
    assert _w.returncode != 0 and (not b.exists())
    u.unlink()
    v = a / "pipe.fifo"
    os.mkfifo(v)
    ak = _run_t([f, str(a), str(b)], A)
    assert ak.returncode != 0 and (not b.exists())
    v.unlink()
    w = a / "lab_config.json"
    w.write_text(json.dumps({"token": "ghp_" + "Z" * 30}))
    ap = _run_t([f, str(a), str(b)], A)
    assert ap.returncode == 3 and (not b.exists())
    w.unlink()
    aq = _run_t([f, str(a), str(b), "--dry-run"], A)
    assert aq.returncode == 0 and (not b.exists())
    al = _run_t([f, str(a), str(b)], A)
    assert al.returncode == 0
    assert (b / "ProductionSpec.md").is_file()
    assert (b / "boards" / "07-crossing.png").is_file()
    assert not (b / "target").exists()
    assert not (b / ".venv").exists()
    assert not (b / "raw.exr").exists()
    assert not (b / "depth.npy").exists()
    x = json.loads((b / "ARCHIVE_MANIFEST.json").read_text())
    assert "ProductionSpec.md" in x["files"]
    assert "boards/07-crossing.png" in x["files"]
    ac = _run_t([f, str(a), str(b)], A)
    assert ac.returncode != 0
    (a / "Measurements.md").write_text("Mean error 2.01/255\n")
    au = _run_t([f, str(a), str(b), "--overwrite"], A)
    assert au.returncode == 0
    assert (b / "Measurements.md").is_file()


def test_w7_fast_bounded_wb_status_tree_cache_and_deep_mode(tmp_path: Path, clone_installed_home):
    tp = tmp_path
    import hashlib
    import statistics
    import time

    env = _env(tp)
    i = tp / "host-tmp"
    i.mkdir()
    env["WB_TMP_DIR"] = str(i)
    clone_installed_home(tmp_path)
    e = _lbin(tp, "wb-status")
    n = _lbin(tp, "wt")

    def _mk_repo_with_origin(name: str) -> tuple[Path, Path]:
        b = tp / "remotes" / f"{name}.git"
        a = tp / "code" / name
        b.parent.mkdir(parents=True, exist_ok=True)
        a.mkdir(parents=True, exist_ok=True)
        _run_ok(["git", "init", "-q", "--bare", "-b", "main", str(b)], env)
        _g("git", str(a), env, "init", "-q", "-b", "main")
        _g("git", str(a), env, "config", "user.email", "t@e.c")
        _g("git", str(a), env, "config", "user.name", "T")
        _g("git", str(a), env, "remote", "add", "origin", str(b))
        (a / "src.rs").write_text("pub fn ok() {}\n")
        _g("git", str(a), env, "add", ".")
        _g("git", str(a), env, "commit", "-q", "-m", "init")
        _g("git", str(a), dict(env, REVIEW_SKIP="seed"), "push", "-q", "-u", "origin", "main")
        _g("git", str(a), env, "fetch", "-q", "origin")
        return a, b

    q = {}
    for nm in (
        "repo-ahead",
        "repo-gap",
        "repo-clean-1",
        "repo-clean-2",
        "repo-clean-3",
        "repo-clean-4",
    ):
        q[nm], _ = _mk_repo_with_origin(nm)
    ra = q["repo-ahead"]
    (ra / "src.rs").write_text("pub fn ok() { /* unpushed */ }\n")
    _g("git", str(ra), env, "add", "src.rs")
    _g("git", str(ra), env, "commit", "-q", "-m", "local ahead commit")
    rg = q["repo-gap"]
    (rg / ".gitignore").write_text("*.glb\n")
    l = b"glTF_VALID_PAYLOAD_V1"
    s = hashlib.sha256(l).hexdigest()
    (rg / "ramp.glb").write_bytes(l)
    (rg / "SHA256SUMS.pinned").write_text(f"{s}  ramp.glb\n")
    _g("git", str(rg), env, "add", ".gitignore", "SHA256SUMS.pinned")
    _g("git", str(rg), env, "commit", "-q", "-m", "manifest gap")
    p = q["repo-clean-1"]
    (p / "mesh.bin").write_bytes(l)
    (p / "SHA256SUMS.pinned").write_text(f"{s}  mesh.bin\n")
    _g("git", str(p), env, "add", "mesh.bin", "SHA256SUMS.pinned")
    _g("git", str(p), env, "commit", "-q", "-m", "valid manifest")
    _g("git", str(p), dict(env, REVIEW_SKIP="seed"), "push", "-q", "origin", "main")
    h = Path(
        _run_ok(
            [n, "create", str(p), "wt-unmerged"], env, capture_output=True, text=True
        ).stdout.strip()
    )
    (h / "src.rs").write_text("pub fn feat() {}\n")
    _g("git", str(h), env, "add", "src.rs")
    _g("git", str(h), env, "commit", "-q", "-m", "unmerged feat")
    y = Path(
        _run_ok(
            [n, "create", str(p), "wt-dirty"], env, capture_output=True, text=True
        ).stdout.strip()
    )
    (y / "src.rs").write_text("pub fn dirty_tracked() {}\n")
    r = Path(
        _run_ok(
            [n, "create", str(p), "wt-detached"], env, capture_output=True, text=True
        ).stdout.strip()
    )
    _g("git", str(r), env, "checkout", "-q", "--detach", "HEAD")
    J = Path(
        _run_ok(
            [n, "create", str(p), "wt-shared"], env, capture_output=True, text=True
        ).stdout.strip()
    )
    C = time.perf_counter()
    x = _run_t([e], env)
    D = (time.perf_counter() - C) * 1000.0
    assert x.returncode == 0 and D <= 1500.0
    z = x.stdout
    a = z.splitlines()
    m = next((ln for ln in a if "repo-ahead" in ln), "")
    H = next((ln for ln in a if "repo-gap" in ln), "")
    o = next((ln for ln in a if "wt-unmerged" in ln), "")
    t = next((ln for ln in a if "wt-dirty" in ln), "")
    u = next((ln for ln in a if "wt-detached" in ln), "")
    assert "+1 ahead of origin/main" in m and "fetched" in m and "needs cross-review" in m
    assert "MANIFEST GAP:" in H
    assert "[unmerged]" in o and "[+1, needs cross-review]" in o
    assert "[1 dirty" in t
    assert "[detached]" in u
    A = REAL_GIT
    c = tp / "git-wrap"
    c.mkdir()
    j = tp / "ls-tree-calls.log"
    _stub(
        c / "git",
        NL.join(
            [
                "#!/bin/sh",
                'case "$*" in',
                f'  *ls-tree*) echo "$*" >> {str(j)!r} ;;',
                "esac",
                f'exec {A!r} "$@"',
                "",
            ]
        ),
    )
    B = dict(env, PATH=f"{c}:{env['PATH']}")
    d = _run_t([e], B)
    assert d.returncode == 0
    assert not j.exists()
    assert "[deferred" not in d.stdout
    for E in ("repo-ahead", "repo-gap", "wt-unmerged", "wt-dirty", "wt-detached"):
        assert E in d.stdout
    g = []
    for _ in range(5):
        t0 = time.perf_counter()
        rb = _run_t([e], env)
        g.append((time.perf_counter() - t0) * 1000.0)
        assert rb.returncode == 0 and "[deferred" not in rb.stdout and "repo-gap" in rb.stdout
    I = statistics.median(g)
    v = 600.0 if os.environ.get("WB_CI_RELAXED_PERF") == "1" else 150.0
    assert I <= v
    F = _run_t([e], dict(env, WB_STATUS_BUDGET_MS="0"))
    assert F.returncode == 0 and "[deferred: use --deep]" in F.stdout
    (p / "mesh.bin").write_bytes(b"CORRUPTED_ON_DISK_BYTES")
    b = i / "skyfoundry-ash-lab-v3"
    b.mkdir()
    with open(b / "bake.png", "wb") as f:
        f.write(b"\x89PNG\r\n\x1a\n" + (b"\x00" * (11 * 1024 * 1024)))
    G = i / "symlink-evil-lab"
    G.symlink_to(b)
    w = _run_t([e], env)
    assert "skyfoundry-ash-lab-v3" not in w.stdout
    k = _run_t([e, "--deep"], env)
    assert k.returncode == 0
    assert "mesh.bin" in k.stdout and "sha-256" in k.stdout.lower()
    assert "skyfoundry-ash-lab-v3" in k.stdout
    assert "symlink-evil-lab" not in k.stdout


def test_fast_w4_r43_archive_exchange_both_sides(tmp_path):
    tp = tmp_path
    a = _load_script("arch_r43", REPO / "bin" / "wb-archive-lab")
    v = tp / "vault"
    (v / "Plans").mkdir(parents=True)
    s = tp / "s43"
    s.mkdir()
    (s / "ok.txt").write_text("NEW\n")
    d = v / "Plans/d43"
    d.mkdir()
    (d / "old.txt").write_text("PRECIOUS_OLD\n")
    rogue = tp / "rogue43"
    rogue.mkdir()
    (rogue / "evil.txt").write_text("UNSCANNED\n")
    st_d = tp / "st43"

    def _swap_stage_at_exch():
        sr = st_d / "archive-stage"
        a = [p for p in sr.iterdir() if ".wb-stage-" in p.name]
        assert len(a) == 1
        os.rename(a[0], tp / "parked43")
        os.rename(rogue, a[0])

    b = {k: os.environ.get(k) for k in ("HOME", "VAULT_DIR", "FACTORIO_WB_STATE")}
    os.environ.update({"HOME": str(tp), "VAULT_DIR": str(v), "FACTORIO_WB_STATE": str(st_d)})
    try:
        rc = a.main([str(s), str(d), "--overwrite"], _before_exchange_hook=_swap_stage_at_exch)
    finally:
        for k, c in b.items():
            if c is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = c
    assert rc == 2 and any((p.read_text() == "PRECIOUS_OLD\n" for p in tp.rglob("old.txt")))


def test_fast_w4_r43_preserve_dist_bind_mount_and_inode_alias(tmp_path: Path):
    tp = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbclean as _wbc

    a = tp / "wt43"
    (a / "dist").mkdir(parents=True)
    (a / ".git").write_text(f"gitdir: {tp / 'fakegd'}\n")
    b = b"ARTIFACT_43"
    (a / "dist/app.bin").write_bytes(b)
    c = __import__("hashlib").sha256(b).hexdigest()
    d = tp / "alias-preserve43"
    (d / "dist").mkdir(parents=True)
    os.link(a / "dist/app.bin", d / "dist/app.bin")
    e = {
        "ok": False,
        "unique": [
            {
                "rel_path": "dist/app.bin",
                "src_path": str(a / "dist/app.bin"),
                "sha256": c,
                "is_exec": False,
                "bytes": len(b),
                "reason": "missing-in-primary",
            }
        ],
        "unsafe": [],
        "primary_repo": "",
    }
    f, _, g = _wbc.preserve_dist_artifacts(a, e, d)
    assert not f and g
    h, _, i = _wbc.preserve_dist_artifacts(
        a,
        e,
        tp / "mnt-preserve43",
        _mountinfo_text=f"99 1 259:2 /wt43/sub {tp / 'mnt-preserve43'} rw - ext4 /dev/nvme0n1p2 rw\n88 1 259:2 / {tp} rw - ext4 /dev/nvme0n1p2 rw\n",
    )
    assert not h and i


def test_fast_w7_r43_wb_status_git_env_isolation(tmp_path):
    a = tmp_path
    g = _load_script("wbs_r43", REPO / "bin" / "wb-status")
    b = REAL_GIT
    e = _ec(a)
    c = a / "ra43"
    d = a / "rb43"
    for r in (c, d):
        _g(b, a, e, "init", "-q", "-b", "main", str(r))
        _g(b, r, e, "config", "user.email", "t@e.com")
        _g(b, r, e, "config", "user.name", "T")
        (r / "f").write_text(r.name)
        _gac(r, e, "c", ".")
    h = _run_t([b, "-C", str(c), "rev-parse", "HEAD"], e).stdout.strip()
    f = os.environ.get("GIT_DIR")
    os.environ["GIT_DIR"] = str(d / ".git")
    try:
        i, j, _ = g._run_line_checked(["git", "-C", str(c), "rev-parse", "HEAD"])
    finally:
        if f is None:
            os.environ.pop("GIT_DIR", None)
        else:
            os.environ["GIT_DIR"] = f
    assert i == 0 and j == h


def test_fast_w4_r44_archive_quarantine_unscanned_dest(tmp_path):
    tp = tmp_path
    b = _load_script("arch_r44", REPO / "bin" / "wb-archive-lab")
    for a in ("_before_exchange_hook", "_at_exchange_syscall_hook"):
        sub = tp / a
        v = sub / "vault"
        (v / "Plans").mkdir(parents=True)
        s = sub / "s"
        s.mkdir()
        (s / "ok.txt").write_text("NEW\n")
        d = v / "Plans/d"
        d.mkdir()
        (d / "old.txt").write_text("PRECIOUS_OLD\n")
        rogue = sub / "rogue"
        rogue.mkdir()
        (rogue / "evil.txt").write_text("UNSCANNED\n")
        st_d = sub / "st"

        def _swap(sr=st_d / "archive-stage", pk=sub / "parked", rg=rogue):
            a = [p for p in sr.iterdir() if ".wb-stage-" in p.name]
            assert len(a) == 1
            os.rename(a[0], pk)
            os.rename(rg, a[0])

        c = {k: os.environ.get(k) for k in ("HOME", "VAULT_DIR", "FACTORIO_WB_STATE")}
        os.environ.update({"HOME": str(sub), "VAULT_DIR": str(v), "FACTORIO_WB_STATE": str(st_d)})
        try:
            rc = b.main([str(s), str(d), "--overwrite"], **{a: _swap})
        finally:
            for k, e in c.items():
                if e is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = e
        assert (
            rc == 2
            and (d / "old.txt").read_text() == "PRECIOUS_OLD\n"
            and (not (d / "evil.txt").exists())
            and (not list(v.rglob("evil.txt")))
        )


def test_fast_w4_r44_primary_dist_bind_mount_blocked(tmp_path: Path):
    tp = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbclean as _wbc

    e = tp / "prim44"
    a = tp / "wt44"
    (e / "dist").mkdir(parents=True)
    (a / "dist").mkdir(parents=True)
    (a / ".git").write_text(f"gitdir: {tp / 'gd44'}\n")
    (a / "dist/app.bin").write_bytes(b"ONLY_COPY")
    os.link(a / "dist/app.bin", e / "dist/app.bin")
    b = _wbc.inspect_unique_dist_artifacts(a, primary_repo=e)
    assert not b["ok"] and len(b["unique"]) == 1
    (e / "dist/app.bin").unlink()
    (e / "dist/app.bin").write_bytes(b"ONLY_COPY")
    d = f"99 1 259:2 /wt44/dist {e / 'dist'} rw - ext4 /dev/nvme0n1p2 rw\n88 1 259:2 / {tp} rw - ext4 /dev/nvme0n1p2 rw\n"
    c = _wbc.inspect_unique_dist_artifacts(a, primary_repo=e, _mountinfo_text=d)
    assert not c["ok"] and len(c["unique"]) == 1


def test_fast_w4_r45_archive_exchange_all_three_cases(tmp_path: Path):
    tp = tmp_path
    am = _load_script("arch_r45", REPO / "bin" / "wb-archive-lab")
    for mode in ("both_mismatch", "rev_fail", "inplace_mut"):
        sub = tp / mode
        v = sub / "vault"
        (v / "Plans").mkdir(parents=True)
        s = sub / "s"
        s.mkdir()
        (s / "ok.txt").write_text("NEW\n")
        d = v / "Plans/d"
        d.mkdir()
        (d / "old.txt").write_text("PRECIOUS_OLD\n")
        rg1 = sub / "rg1"
        rg1.mkdir()
        (rg1 / "evil.txt").write_text("EVIL1\n")
        rg2 = sub / "rg2"
        rg2.mkdir()
        (rg2 / "evil2.txt").write_text("EVIL2\n")
        st = sub / "st"
        orig_ex = am._linux_rename_exchange
        calls = [0]

        def _ex_wrap(*a, _m=mode, _ox=orig_ex, _c=calls, **kw):
            _c[0] += 1
            if _m == "rev_fail" and _c[0] >= 2:
                return (False, 5)
            return _ox(*a, **kw)

        def _hook(
            _m=mode, sr=st / "archive-stage", dd=d, r1=rg1, r2=rg2, pk=sub / "pk", pk2=sub / "pk2"
        ):
            a = [p for p in sr.iterdir() if ".wb-stage-" in p.name]
            assert len(a) == 1
            if _m == "inplace_mut":
                (a[0] / "ok.txt").write_text("MUTATED_AT_SYSCALL\n")
                (a[0] / "sneak.txt").write_text("UNSCANNED\n")
            elif _m == "rev_fail":
                os.rename(a[0], pk)
                os.rename(r1, a[0])
            else:
                os.rename(a[0], pk)
                os.rename(r1, a[0])
                os.rename(dd, pk2)
                os.rename(r2, dd)

        b = {k: os.environ.get(k) for k in ("HOME", "VAULT_DIR", "FACTORIO_WB_STATE")}
        os.environ.update({"HOME": str(sub), "VAULT_DIR": str(v), "FACTORIO_WB_STATE": str(st)})
        am._linux_rename_exchange = _ex_wrap
        try:
            rc = am.main([str(s), str(d), "--overwrite"], _at_exchange_syscall_hook=_hook)
        finally:
            am._linux_rename_exchange = orig_ex
            for k, c in b.items():
                if c is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = c
        assert (
            rc == 2
            and not list(v.rglob("evil*.txt"))
            and not list(v.rglob("sneak.txt"))
            and any(p.read_text() == "PRECIOUS_OLD\n" for p in sub.rglob("old.txt"))
        )


def test_fast_r45_mountinfo_fail_closed_and_git_config_scrub(tmp_path):
    tp = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbclean as _wbc, wbconf as _wbcf

    orig_open = open

    def _deny_mi(f, *a, **kw):
        if str(f) == "/proc/self/mountinfo":
            raise PermissionError("blocked")
        return orig_open(f, *a, **kw)

    import builtins as _bi

    _bi.open = _deny_mi
    try:
        c = _wbc._check_bind_mount_alias(str(tp), [str(tp / "wt")])
    finally:
        _bi.open = orig_open
    assert c is not None
    b = _wbcf.scrub_git_context_env(
        {
            "PATH": "/bin",
            "GIT_DIR": "/x",
            "GIT_NAMESPACE": "ns",
            "GIT_CONFIG_PARAMETERS": "'core.hooksPath=/evil'",
            "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "core.hooksPath",
            "GIT_CONFIG_VALUE_0": "/evil",
        }
    )
    assert (
        "GIT_NAMESPACE" not in b
        and "GIT_CONFIG_PARAMETERS" not in b
        and ("GIT_CONFIG_COUNT" not in b)
        and ("GIT_CONFIG_KEY_0" not in b)
        and (b["PATH"] == "/bin")
    )


def test_fast_r46_archive_before_cleanup_dest_mutation(tmp_path):
    tp = tmp_path
    am = _load_script("arch_r46", REPO / "bin" / "wb-archive-lab")
    v = tp / "vault"
    (v / "Plans").mkdir(parents=True)
    s = tp / "s"
    s.mkdir()
    (s / "ok.txt").write_text("NEW\n")
    d = v / "Plans/d"
    d.mkdir()
    (d / "old.txt").write_text("PRECIOUS_OLD\n")
    st = tp / "st"

    def _corrupt_pub():
        (d / "ok.txt").unlink()

    a = {k: os.environ.get(k) for k in ("HOME", "VAULT_DIR", "FACTORIO_WB_STATE")}
    os.environ.update({"HOME": str(tp), "VAULT_DIR": str(v), "FACTORIO_WB_STATE": str(st)})
    try:
        rc = am.main([str(s), str(d), "--overwrite"], _before_cleanup_hook=_corrupt_pub)
    finally:
        for k, b in a.items():
            if b is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = b
    assert rc == 2 and any((p.read_text() == "PRECIOUS_OLD\n" for p in tp.rglob("old.txt")))


def test_fast_w7_slice(tmp_path: Path):
    f = tmp_path
    import sys as _sys, time as _tm

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbhook as _wbh

    c = _load_script("wbs_fw7", REPO / "bin" / "wb-status")
    j = f / "timings.log"
    now_s = _tm.strftime("%Y-%m-%dT%H:%M:%S")
    j.write_text(
        "".join(f"{now_s}\twait-guard.sh\tpre_tool\tquiet\t0\t1.2\t0.4\n" for _ in range(9000))
    )
    assert (
        _wbh.timing_summary(hours=24, path=str(j), deadline_mono=_tm.perf_counter() - 0.01) is None
    )
    o = c._Deadline(_tm.perf_counter() - 1.0, 10.0, deep=False)
    p = c.section_runtime({"vault_dir": str(f / "vault")}, dl=o)
    assert any("deferred" in ln for ln in p)


def test_fast_r47_archive_noreplace_and_empty_dest_post_verify(tmp_path):
    tp = tmp_path
    am = _load_script("arch_r47", REPO / "bin" / "wb-archive-lab")
    for a in ("new_dest", "empty_dest"):
        sub = tp / a
        v = sub / "vault"
        (v / "Plans").mkdir(parents=True)
        s = sub / "s"
        s.mkdir()
        (s / "ok.txt").write_text("NEW\n")
        d = v / "Plans/d"
        if a == "empty_dest":
            d.mkdir()
        rg = sub / "rg"
        rg.mkdir()
        (rg / "evil.txt").write_text("UNSCANNED\n")
        st = sub / "st"

        def _swap_pre_pub(sr=st / "archive-stage", pk=sub / "pk", r=rg):
            a = [p for p in sr.iterdir() if ".wb-stage-" in p.name]
            assert len(a) == 1
            os.rename(a[0], pk)
            os.rename(r, a[0])

        b = {k: os.environ.get(k) for k in ("HOME", "VAULT_DIR", "FACTORIO_WB_STATE")}
        os.environ.update({"HOME": str(sub), "VAULT_DIR": str(v), "FACTORIO_WB_STATE": str(st)})
        try:
            rc = am.main([str(s), str(d)], _at_exchange_syscall_hook=_swap_pre_pub)
        finally:
            for k, c in b.items():
                if c is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = c
        assert rc == 2 and (not list(v.rglob("evil.txt")))


def test_fast_r48_empty_dest_ok_and_noreplace_fail_closed(tmp_path):
    tp = tmp_path
    am = _load_script("arch_r48", REPO / "bin" / "wb-archive-lab")
    v = tp / "vault"
    (v / "Plans").mkdir(parents=True)
    s = tp / "s"
    s.mkdir()
    (s / "ok.txt").write_text("NEW\n")
    b = v / "Plans/emp"
    b.mkdir()
    st = tp / "st"
    d = {k: os.environ.get(k) for k in ("HOME", "VAULT_DIR", "FACTORIO_WB_STATE")}
    os.environ.update({"HOME": str(tp), "VAULT_DIR": str(v), "FACTORIO_WB_STATE": str(st)})
    try:
        assert am.main([str(s), str(b)]) == 0 and (b / "ok.txt").read_text() == "NEW\n"
        for err_no in (22, 38):
            d_nf = v / "Plans" / f"nf{err_no}"
            c = am._linux_rename_exchange

            def _sim_unsup(*a, _e=err_no, _dd=d_nf, **kw):
                _dd.mkdir(exist_ok=True)
                (_dd / "concurrent.txt").write_text("RACE\n")
                return (False, _e)

            am._linux_rename_exchange = _sim_unsup
            try:
                e = am.main([str(s), str(d_nf)])
            finally:
                am._linux_rename_exchange = c
            assert e != 0 and (d_nf / "concurrent.txt").read_text() == "RACE\n"
    finally:
        for k, f in d.items():
            if f is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = f


def test_fast_w4_slice(tmp_path):
    tp = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbclean as _wbc

    wt = tp / "w4wt"
    pr = tp / "w4pr"
    (wt / "dist").mkdir(parents=True)
    pr.mkdir()
    (wt / ".git").write_text(f"gitdir: {tp / 'gdw4'}\n")
    (wt / "dist/pkg.zip").write_bytes(b"PK123")
    a = _wbc.inspect_unique_dist_artifacts(wt, primary_repo=pr)
    assert not a["ok"] and len(a["unique"]) == 1


def test_fast_w4_r53_r54_skill_file_collision_and_quarantine_report(tmp_path):
    tp = tmp_path
    import io as _io, contextlib as _cl, sys as _sys

    for sp in (str(REPO), str(REPO / "lib")):
        if sp not in _sys.path:
            _sys.path.insert(0, sp)
    import install as _inst

    arch = _load_script("arch_r54", REPO / "bin" / "wb-archive-lab")
    h_col = tp / "hcol"
    _fast_no_orca(h_col)
    e_col = dict(_ec(h_col), FACTORIO_BIN="/bin/true", WB_SKIP_VAULT_SEED="1")
    f_sk = h_col / ".agents/skills/cross-review"
    f_sk.parent.mkdir(parents=True, exist_ok=True)
    f_sk.write_text("PRECIOUS_USER_REGULAR_FILE\n")
    with _inproc_env(e_col):
        assert (
            _inst.main([]) != 0
            and f_sk.is_file()
            and f_sk.read_text() == "PRECIOUS_USER_REGULAR_FILE\n"
        )
        assert (
            _inst.main(["--symlink"]) != 0
            and f_sk.is_file()
            and f_sk.read_text() == "PRECIOUS_USER_REGULAR_FILE\n"
        )
    s_lab = tp / "s54"
    s_lab.mkdir()
    (s_lab / "new.txt").write_text("NEW54\n")
    v_dir = tp / "v54"
    d_out = v_dir / "Plans/out54"
    d_out.mkdir(parents=True)
    (d_out / "01_first.txt").write_text("FIRST54\n")
    (d_out / "02_second.txt").write_text("SECOND54\n")
    st_dir = tp / "st54"
    orig_lex = arch._linux_rename_exchange
    swapped = [False]

    def _swap_first_before_qmove(pa, pb, *a, **kw):
        if not swapped[0] and str(pa) == "01_first.txt":
            swapped[0] = True
            b = kw["src_dir_fd"]
            os.unlink("01_first.txt", dir_fd=b)
            c = os.open("01_first.txt", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=b)
            os.write(c, b"UNRELATED_FIRST_54\n")
            os.close(c)
        return orig_lex(pa, pb, *a, **kw)

    err_buf = _io.StringIO()
    arch._linux_rename_exchange = _swap_first_before_qmove
    try:
        with (
            _inproc_env(_ec(tp), {"VAULT_DIR": str(v_dir), "FACTORIO_WB_STATE": str(st_dir)}),
            _cl.redirect_stderr(err_buf),
        ):
            assert arch.main([str(s_lab), str(d_out), "--overwrite"]) == 0
    finally:
        arch._linux_rename_exchange = orig_lex
    err_txt = err_buf.getvalue()
    assert (
        "untouched" not in err_txt.lower()
        and "quarantine" in err_txt.lower()
        and ".wb-rmq-" in err_txt
    )
    assert any(p.read_text() == "UNRELATED_FIRST_54\n" for p in st_dir.rglob("01_first.txt"))


def test_fast_w4_w7_r55_bin_ownership_and_streaming_manifest_budget(tmp_path):
    c = tmp_path
    import sys as _sys, time as _tm

    for p in (str(REPO), str(REPO / "lib")):
        if p not in _sys.path:
            _sys.path.insert(0, p)
    import install as _inst, wbverify as _wbv

    wbs = _load_script("wbs_r55", REPO / "bin" / "wb-status")
    rg = REAL_GIT
    h = c / "hb55"
    _fast_no_orca(h)
    e = dict(_ec(h), FACTORIO_BIN="/bin/true")
    (h / ".local/bin").mkdir(parents=True, exist_ok=True)
    ub = h / ".local/bin" / "wb-run"
    ub.write_text("#!/bin/sh\necho USER_WBRUN_55\n")
    ub.chmod(0o755)
    with _inproc_env(e):
        assert (
            _inst.run_install_with_rollback(
                _inst.argparse.Namespace(
                    action="install",
                    symlink=False,
                    systemd=False,
                    harnesses=None,
                    dry_run=True,
                    check_after=False,
                    tx_id="",
                    read_only=False,
                )
            )
            != 0
        )
        assert (
            _inst.run_install_with_rollback(
                _inst.argparse.Namespace(
                    action="install",
                    symlink=False,
                    systemd=False,
                    harnesses=None,
                    dry_run=False,
                    check_after=False,
                    tx_id="",
                    read_only=False,
                )
            )
            != 0
        )
    assert ub.read_text() == "#!/bin/sh\necho USER_WBRUN_55\n"
    ub.unlink()
    with _inproc_env(e):
        assert _inst.main([]) == 0
    ub.write_text("#!/bin/sh\necho MODIFIED_POST_INSTALL_55\n")
    with _inproc_env(e):
        assert _inst.main(["uninstall"]) == 0
    assert (
        ub.is_file()
        and "MODIFIED_POST_INSTALL_55" in ub.read_text()
        and not (h / ".local/bin" / "wb-verify").exists()
    )
    r = c / "big55"
    b = c / "big55.git"
    _init_bare(b, e)
    _g(rg, c, e, "init", "-q", "-b", "main", str(r))
    _setup_repo_cfg(r, b, e)
    (r / "assets").mkdir(parents=True)
    (r / "assets/a.glb").write_bytes(b"GLB")
    big_doc = {"assets": [{"path": "a.glb", "note": "x" * 120} for _ in range(2200)]}
    (r / "assets/r33_glb_manifest.json").write_text(json.dumps(big_doc))
    _gac(r, e, "big", ".")
    _push_seed(r, e, "main")
    t0 = _tm.perf_counter()
    res_sh = _wbv.verify_committed_tree_manifests(
        str(r), rev="HEAD", verify_hashes=False, max_manifest_blob_bytes=65536
    )
    el_ms = (_tm.perf_counter() - t0) * 1000.0
    assert (
        res_sh.get("deferred_oversized") is True
        and res_sh.get("transient_error") is True
        and el_ms < 120.0
    )
    assert (
        _wbv.verify_committed_tree_manifests(str(r), rev="HEAD", verify_hashes=False)["ok"] is True
    )


def test_wb_clean_orca_worktrees_prunes_clean_integration_ancestors(tmp_path: Path):
    import shutil as _shutil
    import time as _time

    repo = tmp_path / "code" / "demo-int"
    repo.mkdir(parents=True)
    cfg_file = tmp_path / ".config" / "factorio-workbench" / "config.json"
    cfg_file.parent.mkdir(parents=True, exist_ok=True)
    cfg_file.write_text(json.dumps({"code_dir": str(tmp_path / "code")}), encoding="utf-8")
    env = _env(
        tmp_path,
        {
            "WB_CONFIG": str(cfg_file),
            "GIT_AUTHOR_NAME": "T",
            "GIT_AUTHOR_EMAIL": "t@e",
            "GIT_COMMITTER_NAME": "T",
            "GIT_COMMITTER_EMAIL": "t@e",
        },
    )
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], env=env, check=True)
    (repo / ".gitignore").write_text("target/\n.env*\n", encoding="utf-8")
    (repo / ".wb.toml").write_text('integration_branch = "davedavidson/r34-integration"\n', encoding="utf-8")
    (repo / "Cargo.toml").write_text("[package]\nname = 'demo'\nversion = '0.1.0'\n", encoding="utf-8")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "."], env=env, check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "init"], env=env, check=True)

    ws_root = tmp_path / "orca" / "workspaces" / "demo-int"
    ws_root.mkdir(parents=True)
    wt_int = ws_root / "r34-integration"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-qb", "davedavidson/r34-integration", str(wt_int), "main"],
        env=env,
        check=True,
    )
    (wt_int / "a.txt").write_text("slice-1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_int), "commit", "-qam", "slice-1"], env=env, check=True)
    slice_tip = subprocess.check_output(["git", "-C", str(wt_int), "rev-parse", "HEAD"], env=env, text=True).strip()

    wt_clean_slice = ws_root / "r34s1-clean"
    wt_masked_slice = ws_root / "r34s2-masked"
    wt_skip_slice = ws_root / "r34s2b-skip-worktree"
    wt_sparse_slice = ws_root / "r34s2c-sparse"
    wt_bad_target = ws_root / "r34s3-draft-in-target"
    for p, br in (
        (wt_clean_slice, "davedavidson/r34s1-clean"),
        (wt_masked_slice, "davedavidson/r34s2-masked"),
        (wt_skip_slice, "davedavidson/r34s2b-skip-worktree"),
        (wt_sparse_slice, "davedavidson/r34s2c-sparse"),
        (wt_bad_target, "davedavidson/r34s3-draft-in-target"),
    ):
        subprocess.run(
            ["git", "-C", str(repo), "worktree", "add", "-qb", br, str(p), slice_tip],
            env=env,
            check=True,
        )

    # Advance r34-integration past slice_tip so the slices are strict ancestors
    (wt_int / "a.txt").write_text("wave-2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(wt_int), "commit", "-qam", "wave-2"], env=env, check=True)

    # Equal-tip worktree at integration tip must NOT be auto-pruned
    wt_equal = ws_root / "r34s4-equal-tip"
    subprocess.run(
        ["git", "-C", str(repo), "worktree", "add", "-qb", "davedavidson/r34s4-equal-tip", str(wt_equal), "davedavidson/r34-integration"],
        env=env,
        check=True,
    )

    # Clean slice has recognized Cargo target cache
    (wt_clean_slice / "target" / "debug" / "deps").mkdir(parents=True)
    (wt_clean_slice / "target" / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8")
    (wt_clean_slice / "target" / "debug" / "deps" / "libdemo.rlib").write_bytes(b"ok")

    # Split-index assume-unchanged & skip-worktree, plus sparseCheckout=true (materialized) must all block removal
    subprocess.run(["git", "-C", str(wt_masked_slice), "update-index", "--assume-unchanged", "a.txt"], env=env, check=True)
    subprocess.run(["git", "-C", str(wt_masked_slice), "update-index", "--split-index"], env=env, check=True)
    (wt_masked_slice / "a.txt").write_text("secret masked edit\n", encoding="utf-8")

    subprocess.run(["git", "-C", str(wt_skip_slice), "update-index", "--skip-worktree", "a.txt"], env=env, check=True)
    subprocess.run(["git", "-C", str(wt_skip_slice), "update-index", "--split-index"], env=env, check=True)
    (wt_skip_slice / "a.txt").write_text("secret skip edit\n", encoding="utf-8")

    subprocess.run(["git", "-C", str(repo), "config", "extensions.worktreeConfig", "true"], env=env, check=True)
    subprocess.run(["git", "-C", str(wt_sparse_slice), "config", "--worktree", "core.sparseCheckout", "true"], env=env, check=True)

    # Unrecognized draft inside target/ on wt_bad_target must block removal
    (wt_bad_target / "target").mkdir(parents=True)
    (wt_bad_target / "target" / "CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8")
    (wt_bad_target / "target" / "draft.notes").write_text("keep\n", encoding="utf-8")

    now = _time.time()
    old_ts = now - 48 * 3600.0
    all_wts = [wt_int, wt_clean_slice, wt_masked_slice, wt_skip_slice, wt_sparse_slice, wt_bad_target, wt_equal]

    def _age_all() -> None:
        for p in all_wts:
            if not p.exists():
                continue
            for cur, dirs, files in os.walk(p, topdown=False):
                for fn in files:
                    os.utime(os.path.join(cur, fn), (old_ts, old_ts))
                for dn in dirs:
                    os.utime(os.path.join(cur, dn), (old_ts, old_ts))
            os.utime(p, (old_ts, old_ts))

    _age_all()

    wt_payload = [
        {
            "id": f"r::{p}",
            "path": str(p),
            "displayName": p.name,
            "hostId": "local",
            "isMainWorktree": False,
            "isPinned": False,
            "isActive": False,
            "lastActivityAt": int(old_ts * 1000),
            "createdAt": int(old_ts * 1000),
        }
        for p in all_wts
    ]
    orca_stub = tmp_path / "bin" / "orca"
    # Simulate concurrent reset of integration branch inside `orca worktree rm` to prove slice branch ref is never lost
    _stub(
        orca_stub,
        NL.join(
            [
                "#!/usr/bin/env python3",
                "import json, os, subprocess, sys",
                "args = sys.argv[1:]",
                "if args == ['--help']:",
                "    print('orca worktree agent-context')",
                "    sys.exit(0)",
                f"wts = json.loads({json.dumps(json.dumps(wt_payload))})",
                "if args[:2] == ['worktree', 'list']:",
                "    live = [w for w in wts if os.path.isdir(w['path'])]",
                "    print(json.dumps({'ok': True, 'result': {'worktrees': live}}))",
                "elif args[:2] == ['worktree', 'ps']:",
                "    live = [w for w in wts if os.path.isdir(w['path'])]",
                "    print(json.dumps({'ok': True, 'result': {'worktrees': [{'path': w['path'], 'liveTerminalCount': 0, 'agents': []} for w in live]}}))",
                "elif args[:2] == ['worktree', 'rm']:",
                "    assert '--delete-branch' not in args, f'unexpected --delete-branch: {args}'",
                "    sel = args[args.index('--worktree') + 1]",
                "    p = sel.split('::', 1)[1] if '::' in sel else sel.removeprefix('path:')",
                f"    subprocess.run(['git', '-C', {str(wt_int)!r}, 'reset', '--hard', 'main'], check=True)",
                f"    subprocess.run(['git', '-C', {str(repo)!r}, 'worktree', 'remove', '--force', p], check=True)",
                "    print(json.dumps({'ok': True, 'result': {'removed': True, 'branchDeleted': False}}))",
                "else:",
                "    sys.exit(1)",
                "",
            ]
        ),
    )

    if str(REPO / "lib") not in sys.path:
        sys.path.insert(0, str(REPO / "lib"))
    import wbclean

    # Tagged non-Cargo target containing a.o and draft.notes is NEVER disposable!
    non_cargo_dir = tmp_path / "non-cargo-tagged"
    (non_cargo_dir / "target").mkdir(parents=True)
    (non_cargo_dir / "target" / "CACHEDIR.TAG").write_text(
        "Signature: 8a477f597d28d172789f06886806bc55\n", encoding="utf-8"
    )
    (non_cargo_dir / "target" / "a.o").write_bytes(b"obj")
    (non_cargo_dir / "target" / "draft.notes").write_text("precious\n", encoding="utf-8")
    assert wbclean._is_disposable_ignored(non_cargo_dir, "target/") is False

    with _inproc_env(env):
        # Unattended auto_mode=True stays conservative (only prunes remote-main ancestors)
        res_auto = wbclean.clean_orca_worktrees(
            orca_bin=str(orca_stub), min_age_hours=24.0, auto_mode=True, dry_run=False, now=now
        )
        assert res_auto["removed"] == [] and wt_clean_slice.is_dir()

        # Isolated global ~/.gitconfig core.sparseCheckout=true must also block even when local repo config omits it
        (tmp_path / ".gitconfig").write_text("[core]\n\tsparseCheckout = true\n", encoding="utf-8")
        try:
            assert wbclean.has_masked_or_sparse_checkout(wt_clean_slice) is True
            assert wbclean._git_clean_integration_target(
                wt_clean_slice, slice_tip, "refs/heads/davedavidson/r34s1-clean"
            ) is None
        finally:
            (tmp_path / ".gitconfig").unlink(missing_ok=True)

        # Untrusted repo outside code_dir (even with .wb.toml integration_branch) must fail closed
        untrusted_repo = tmp_path / "outside" / "untrusted-int"
        untrusted_repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(untrusted_repo)], env=env, check=True)
        (untrusted_repo / ".wb.toml").write_text('integration_branch = "feat-integration"\n', encoding="utf-8")
        (untrusted_repo / "f.txt").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(untrusted_repo), "add", "."], env=env, check=True)
        subprocess.run(["git", "-C", str(untrusted_repo), "commit", "-qm", "c1"], env=env, check=True)
        ut_c1 = subprocess.check_output(["git", "-C", str(untrusted_repo), "rev-parse", "HEAD"], env=env, text=True).strip()
        ut_int = tmp_path / "outside" / "ws" / "feat-integration"
        ut_slice = tmp_path / "outside" / "ws" / "slice-a"
        subprocess.run(["git", "-C", str(untrusted_repo), "worktree", "add", "-qb", "feat-integration", str(ut_int), "main"], env=env, check=True)
        (ut_int / "f.txt").write_text("2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ut_int), "commit", "-qam", "c2"], env=env, check=True)
        subprocess.run(["git", "-C", str(untrusted_repo), "worktree", "add", "-qb", "slice-a", str(ut_slice), ut_c1], env=env, check=True)
        assert wbclean._git_clean_integration_target(ut_slice, ut_c1, "refs/heads/slice-a") is None

        # Mismatched .wb.toml integration_branch must reject unrelated checked-out *-integration branches
        (repo / ".wb.toml").write_text('integration_branch = "davedavidson/r35-integration"\n', encoding="utf-8")
        try:
            assert wbclean._git_clean_integration_target(
                wt_clean_slice, slice_tip, "refs/heads/davedavidson/r34s1-clean"
            ) is None
            res_mismatch = wbclean.clean_orca_worktrees(
                orca_bin=str(orca_stub), min_age_hours=24.0, auto_mode=False, dry_run=True, now=now
            )
            assert res_mismatch["removed"] == []
        finally:
            (repo / ".wb.toml").write_text('integration_branch = "davedavidson/r34-integration"\n', encoding="utf-8")

        # Repo without a recognized main/master base must fail closed
        no_base_repo = tmp_path / "code" / "no-base"
        no_base_repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "trunk", str(no_base_repo)], env=env, check=True)
        (no_base_repo / ".wb.toml").write_text('integration_branch = "feat-integration"\n', encoding="utf-8")
        (no_base_repo / "f.txt").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(no_base_repo), "add", "."], env=env, check=True)
        subprocess.run(["git", "-C", str(no_base_repo), "commit", "-qm", "c1"], env=env, check=True)
        nb_c1 = subprocess.check_output(["git", "-C", str(no_base_repo), "rev-parse", "HEAD"], env=env, text=True).strip()
        nb_int = tmp_path / "orca" / "workspaces" / "no-base" / "feat-integration"
        nb_slice = tmp_path / "orca" / "workspaces" / "no-base" / "slice-a"
        subprocess.run(["git", "-C", str(no_base_repo), "worktree", "add", "-qb", "feat-integration", str(nb_int), "trunk"], env=env, check=True)
        (nb_int / "f.txt").write_text("2\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(nb_int), "commit", "-qam", "c2"], env=env, check=True)
        subprocess.run(["git", "-C", str(no_base_repo), "worktree", "add", "-qb", "slice-a", str(nb_slice), nb_c1], env=env, check=True)
        assert wbclean._git_clean_integration_target(nb_slice, nb_c1, "refs/heads/slice-a") is None

        # Target at base tip (ahead == 0) with a strict ancestor candidate in an isolated repo must fail closed
        ab_repo = tmp_path / "code" / "at-base"
        ab_repo.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", "-b", "main", str(ab_repo)], env=env, check=True)
        (ab_repo / ".wb.toml").write_text('integration_branch = "davedavidson/at-main-integration"\n', encoding="utf-8")
        (ab_repo / "f.txt").write_text("1\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(ab_repo), "add", "."], env=env, check=True)
        subprocess.run(["git", "-C", str(ab_repo), "commit", "-qm", "c1"], env=env, check=True)
        ab_c1 = subprocess.check_output(["git", "-C", str(ab_repo), "rev-parse", "HEAD"], env=env, text=True).strip()
        subprocess.run(["git", "-C", str(ab_repo), "commit", "--allow-empty", "-qm", "c2"], env=env, check=True)
        wt_at_main_int = tmp_path / "orca" / "workspaces" / "at-base" / "at-main-integration"
        wt_anc_of_main = tmp_path / "orca" / "workspaces" / "at-base" / "anc-of-main"
        subprocess.run(["git", "-C", str(ab_repo), "worktree", "add", "-qb", "davedavidson/at-main-integration", str(wt_at_main_int), "main"], env=env, check=True)
        subprocess.run(["git", "-C", str(ab_repo), "worktree", "add", "-qb", "davedavidson/anc-of-main", str(wt_anc_of_main), ab_c1], env=env, check=True)
        assert wbclean._git_clean_integration_target(wt_anc_of_main, ab_c1, "refs/heads/davedavidson/anc-of-main") is None

        # Dry-run reports planned removal + preserved branch without mutating disk
        res_dry = wbclean.clean_orca_worktrees(
            orca_bin=str(orca_stub), min_age_hours=24.0, auto_mode=False, dry_run=True, now=now
        )
        assert [r["name"] for r in res_dry["removed"]] == ["r34s1-clean"]
        assert res_dry["removed"][0]["branch_preserved"] == "refs/heads/davedavidson/r34s1-clean"
        assert res_dry["removed"][0]["merged_into"] == "refs/heads/davedavidson/r34-integration"
        assert wt_clean_slice.is_dir()

        # Prunable/deleted integration target directory must NOT qualify as a live integration target
        saved_int = tmp_path / "saved-int"
        _shutil.move(str(wt_int), str(saved_int))
        try:
            res_prunable = wbclean.clean_orca_worktrees(
                orca_bin=str(orca_stub), min_age_hours=24.0, auto_mode=False, dry_run=False, now=now
            )
            assert res_prunable["removed"] == [] and wt_clean_slice.is_dir()
        finally:
            _shutil.move(str(saved_int), str(wt_int))
            _age_all()

        # Manual prune removes clean strict integration ancestor worktree while preserving slice branch ref
        res_manual = wbclean.clean_orca_worktrees(
            orca_bin=str(orca_stub), min_age_hours=24.0, auto_mode=False, dry_run=False, now=now
        )
        assert [r["name"] for r in res_manual["removed"]] == ["r34s1-clean"], res_manual
        assert not wt_clean_slice.exists()
        # Even though the stub reset r34-integration to main during rm, r34s1-clean's branch & commit remain intact!
        assert (
            subprocess.check_output(
                ["git", "-C", str(repo), "rev-parse", "refs/heads/davedavidson/r34s1-clean"], env=env, text=True
            ).strip()
            == slice_tip
        )
        # And now that r34-integration is at main (not ahead of base), no further integration pruning happens
        res_not_ahead = wbclean.clean_orca_worktrees(
            orca_bin=str(orca_stub), min_age_hours=24.0, auto_mode=False, dry_run=False, now=now
        )
        assert res_not_ahead["removed"] == []
        for kept in (wt_int, wt_masked_slice, wt_skip_slice, wt_sparse_slice, wt_bad_target, wt_equal):
            assert kept.is_dir()
