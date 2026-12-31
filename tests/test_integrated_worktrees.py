"""Integration sweeps run only against disposable Git repositories."""

import fcntl
import hashlib
import json
import os
import statistics
import subprocess
import time

import pytest

from _wb_test_helpers import REPO, _env, _fast_no_orca, _stub


class Workspace:
    def __init__(self, home):
        self.home = home
        self.repo = home / "code/demo"
        self.root = home / "orca/workspaces/demo"
        self.state = home / "state"
        self.repo.mkdir(parents=True)
        self.root.mkdir(parents=True)
        self.env = _env(home, {"FACTORIO_WB_STATE": str(self.state)})
        _fast_no_orca(home)
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.com")
        (self.repo / ".gitignore").write_text(
            "target/\n.env*\ndist/\nrelease/\n__pycache__/\n*.pyc\n"
        )
        (self.repo / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n')
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.target = self.add("feat-integration", "main")
        self.commit("first")

    def git(self, *args, cwd=None):
        return subprocess.check_output(
            ["git", *args], cwd=cwd or self.repo, env=self.env, text=True
        ).strip()

    def add(self, name, start="first"):
        path = self.root / name
        self.git("worktree", "add", "-qb", name, str(path), start)
        return path

    def commit(self, name):
        (self.target / "file").write_text(name)
        self.git("add", ".", cwd=self.target)
        self.git("commit", "-qm", name, cwd=self.target)
        self.git("tag", name, cwd=self.target)

    def run(self, tool, *args, cwd=None, success=True):
        result = subprocess.run(
            [REPO / "bin" / tool, *args], cwd=cwd or self.repo, env=self.env,
            capture_output=True, text=True,
        )
        assert (result.returncode == 0) == success, (result.stdout, result.stderr)
        return result.stdout + result.stderr

    def sweep(self, *args, **kwargs):
        return self.run(
            "wb-rm-worktree", "--repo", self.repo, "--merged-into", "feat-integration",
            *args, **kwargs,
        )


@pytest.fixture
def ws(tmp_path):
    workspace = Workspace(tmp_path)
    workspace.commit("second")
    return workspace


def test_sweep_exclusions_and_recursive_cache_guards(ws):
    protected = [ws.repo, ws.target, ws.add("fresh", "feat-integration")]
    locked = ws.add("locked")
    ws.git("worktree", "lock", str(locked))
    caller = ws.add("caller")
    subdir = caller / "subdir"
    subdir.mkdir()
    protected.extend([locked, caller])
    files = [
        ".env.local", "target/manual-backup.blend", "target/release/custom-export.zip",
        "crate/target/deep/shot.PNG", "__pycache__/notes.md", "target/data.json",
        "target/notes.scratch", "target/private/draft",
        "untracked\nnew", ".gitignore",
    ]
    for index, name in enumerate(files):
        path = ws.add(f"unsafe-{index}")
        file = path / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text("private")
        protected.append(path)
    staged = ws.add("staged")
    ws.git("rm", "-q", ".gitignore", cwd=staged)
    escaped = ws.add("escaped")
    (escaped / "target").mkdir()
    (escaped / "target/link").symlink_to(ws.repo)
    protected.extend([staged, escaped])
    pending = ws.add("pending")
    ws.git("commit", "-qm", "pending", "--allow-empty", cwd=pending)
    protected.append(pending)

    clean = ws.add("clean")
    for name in ("deps/libdemo.rlib", ".fingerprint/demo-0123456789abcdef/lib-demo.json"):
        file = clean / "target/debug" / name
        file.parent.mkdir(parents=True)
        file.write_bytes(b"build")
    preview = ws.sweep("--all-integrated", "--dry-run", "--json", cwd=subdir)
    assert str(clean) in json.dumps(json.loads(preview))
    assert clean.exists()
    output = ws.sweep("--all-integrated", cwd=subdir)
    assert not clean.exists()
    for path in protected:
        assert path.is_dir() and str(path) in output
    assert ws.git("rev-parse", "clean") == ws.git("rev-parse", "first")


def test_explicit_equal_tip_and_target_protection(ws):
    fresh = ws.add("fresh", "feat-integration")
    ws.sweep(success=False)
    ws.sweep("--all-integrated", "--candidates", "fresh", success=False)
    ws.sweep("--candidates", "feat-integration", success=False)
    ws.sweep("--candidates", "missing,fresh", success=False)
    assert fresh.exists() and ws.target.exists()
    ws.sweep("--candidates", "fresh", "--delete-branch")
    assert not fresh.exists()
    assert not ws.git("branch", "--list", "fresh")
    assert ws.target.exists()


def test_explicit_mixed_git_and_wt_candidates(ws):
    first = ws.add("one")
    second = ws.add("two")
    untouched = ws.add("untouched")
    cards = ws.state / "wt/cards.json"
    cards.parent.mkdir(parents=True)
    cards.write_text(json.dumps({
        "task-two": {"repo": str(ws.repo), "path": str(second), "branch": "two"},
    }))
    ws.sweep("--candidates", "one,task-two", "--delete-branch")
    assert not first.exists() and not second.exists() and untouched.is_dir()
    assert json.loads(cards.read_text()) == {}
    assert not ws.git("branch", "--list", "one", "two")


def test_shared_lock_and_preservation(ws):
    path = ws.add("archive")
    (path / "dist").mkdir()
    (path / "dist/output.zip").write_bytes(b"unique")
    dest = ws.home / "saved"
    lock = ws.state / "wb-clean/clean.lock"
    lock.parent.mkdir(parents=True, exist_ok=True)
    args = ("--candidates", f"path:{path}", "--preserve-dist", dest)
    with lock.open("w") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        ws.env["WB_CLEAN_LOCK_TIMEOUT"] = "0"
        assert "clean.lock" in ws.sweep(*args, success=False)
    ws.sweep("--candidates", "archive", success=False)
    ws.sweep(*args, "--dry-run")
    assert path.exists() and not dest.exists()
    ws.sweep(*args)
    assert not path.exists()
    assert (dest / "dist/output.zip").read_bytes() == b"unique"


@pytest.mark.parametrize("change", ["terminal", "worker", "artifact", "lock", "target"])
def test_rechecks_before_removing(ws, change):
    path = ws.add("busy")
    _stub(ws.home / ".local/bin/orca", """#!/bin/sh
case "$*" in
    --help) echo worktree ;;
    "worktree list --json") cat "$HOME/list" ;;
    "worktree ps --json")
        if test -f "$HOME/queried"; then
            case "$CHANGE" in
                artifact) touch "$CHECKOUT/.env.late" ;;
                lock) git -C "$CHECKOUT" worktree lock "$CHECKOUT" ;;
                target) git -C "$TARGET" commit --allow-empty -qm advance ;;
            esac
            cat "$HOME/busy"
        else touch "$HOME/queried" && cat "$HOME/list"
        fi ;;
    *) touch "$HOME/unexpected"; exit 1 ;;
esac
""")
    ws.env.update(CHANGE=change, CHECKOUT=str(path), TARGET=str(ws.target))
    for name in ("list", "busy"):
        entry = {"path": str(path), "id": "test", "liveTerminalCount": 0}
        if name == "busy" and change == "terminal":
            entry["liveTerminalCount"] = 1
        if name == "busy" and change == "worker":
            entry["workers"] = [{"state": "working"}]
        (ws.home / name).write_text(json.dumps({
            "ok": True, "result": {"worktrees": [entry]},
        }))
    output = ws.sweep("--candidates", "busy", success=False)
    expected = {
        "artifact": ".env.late", "lock": "locked", "target": "target changed",
    }.get(change, "active")
    assert expected in output and path.exists()
    assert not (ws.home / "unexpected").exists()


def test_wb_status_groups_only_clean_ancestors_and_reads_latest_receipt(ws):
    ws.commit("third")
    manifest = ws.target / "SHA256SUMS.pinned"
    manifest.write_text("0" * 64 + "  missing.bin\n")
    ws.commit("gap-tip")
    ws.add("manifest-gap", "gap-tip")
    manifest.unlink()
    ws.commit("fourth")
    for index, tip in enumerate(("first", "second", "third")):
        ws.add(f"slice-{index}", tip)
    (ws.add("dirty") / "untracked").touch()
    pending = ws.add("pending")
    ws.git("commit", "-qm", "pending", "--allow-empty", cwd=pending)
    ws.add("fresh", "feat-integration")
    common = ws.repo / ".git"
    tree = ws.git("rev-parse", "feat-integration^{tree}")
    digest = hashlib.sha256(os.fsencode(common)).hexdigest()
    directory = ws.state / "test-receipts" / digest / tree
    directory.mkdir(parents=True)
    for stamp, tier in enumerate(("full", "slice"), 1):
        (directory / f"{tier}-abc.json").write_text(json.dumps({
            "tree_oid": tree, "tier": tier, "timestamp": stamp,
        }))
    ws.run("wb-status")
    timings = []
    for _ in range(5):
        start = time.perf_counter()
        output = ws.run("wb-status")
        timings.append((time.perf_counter() - start) * 1000)
        assert output.count("3 integrated slices [merged -> feat-integration]") == 1
        assert "wb-rm-worktree --merged-into feat-integration --all-integrated --dry-run" in output
        assert "slice-0" not in output
        gap = next(line for line in output.splitlines() if "Orca manifest-gap" in line)
        assert "MANIFEST GAP" in gap
        for name in ("dirty", "pending", "fresh", "feat-integration"):
            assert f"Orca {name}" in output
        assert "[wb-test:slice]" in output and "[wb-test:full]" not in output
    median = statistics.median(timings)
    print(f"wb-status median {median:.1f} ms")
    assert median <= (600 if os.getenv("WB_CI_RELAXED_PERF") == "1" else 150)
    deep = ws.run("wb-status", "--deep")
    assert all(f"slice-{index}" in deep for index in range(3))


def test_wb_status_deep_groups_reconciled_manifest_ancestors_without_hiding_real_gaps(ws):
    asset = ws.target / "asset.bin"
    other = ws.target / "other.txt"
    manifest = ws.target / "SHA256SUMS.pinned"
    asset.write_bytes(b"v2-bytes")
    other.write_text("touchable\n")
    stale_sha = hashlib.sha256(b"v1-bytes").hexdigest()
    manifest.write_text(f"{stale_sha}  asset.bin\n")
    ws.git("add", ".", cwd=ws.target)
    ws.git("commit", "-qm", "stale-hash-slice", cwd=ws.target)
    ws.git("tag", "stale-hash-tip", cwd=ws.target)
    reconciled_slice = ws.add("reconciled-hash-slice", "stale-hash-tip")

    # Split-index --assume-unchanged entry living in sharedindex.<sha>
    masked_slice = ws.add("masked-disk-drift", "stale-hash-tip")
    ws.git("update-index", "--assume-unchanged", "asset.bin", cwd=masked_slice)
    ws.git("update-index", "--split-index", cwd=masked_slice)
    ws.git("update-index", "--refresh", cwd=masked_slice)
    (masked_slice / "asset.bin").write_bytes(b"tampered-on-disk")

    # Split-index --skip-worktree entry living in sharedindex.<sha>
    skip_slice = ws.add("skip-worktree-drift", "stale-hash-tip")
    ws.git("update-index", "--skip-worktree", "asset.bin", cwd=skip_slice)
    ws.git("update-index", "--split-index", cwd=skip_slice)
    ws.git("update-index", "--refresh", cwd=skip_slice)
    (skip_slice / "asset.bin").write_bytes(b"skipped-on-disk")

    # Per-worktree core.sparseCheckout=true with all tracked files materialized on disk
    sparse_slice = ws.add("sparse-materialized", "stale-hash-tip")
    ws.git("config", "extensions.worktreeConfig", "true")
    ws.git("config", "--worktree", "core.sparseCheckout", "true", cwd=sparse_slice)

    # Missing file on slice must still surface as MANIFEST GAP even after target fixes manifest
    manifest.write_text(f"{stale_sha}  missing.bin\n")
    ws.git("add", ".", cwd=ws.target)
    ws.git("commit", "-qm", "missing-path-slice", cwd=ws.target)
    ws.git("tag", "missing-path-tip", cwd=ws.target)
    ws.add("missing-path-slice", "missing-path-tip")

    # Reconcile SHA256SUMS.pinned on feat-integration tip
    real_sha = hashlib.sha256(b"v2-bytes").hexdigest()
    manifest.write_text(f"{real_sha}  asset.bin\n")
    ws.git("add", ".", cwd=ws.target)
    ws.git("commit", "-qm", "reconcile-manifest", cwd=ws.target)

    fast_out = ws.run("wb-status")
    deep_out = ws.run("wb-status", "--deep")
    assert "1 integrated slices [merged -> feat-integration]" in fast_out
    assert "1 integrated slices [merged -> feat-integration]" in deep_out
    assert "    - Orca reconciled-hash-slice" in deep_out
    assert "reconciled-hash-slice [unmerged]" not in deep_out
    for blocked in ("masked-disk-drift", "skip-worktree-drift", "sparse-materialized"):
        assert f"Orca {blocked}" in fast_out
        assert f"    - Orca {blocked}" not in deep_out
    missing_deep = next(ln for ln in deep_out.splitlines() if "Orca missing-path-slice" in ln)
    assert "MANIFEST GAP" in missing_deep
    masked_deep = next(ln for ln in deep_out.splitlines() if "Orca masked-disk-drift" in ln)
    assert "MANIFEST GAP" in masked_deep

    # If feat-integration itself still has an unreconciled hash mismatch:
    # fast mode is path-only (still groups reconciled-hash-slice), whereas --deep verifies blob hashes and refuses to hide it.
    bad_sha = "f" * 64
    manifest.write_text(f"{bad_sha}  asset.bin\n")
    ws.git("add", ".", cwd=ws.target)
    ws.git("commit", "-qm", "break-target-manifest", cwd=ws.target)
    broken_fast = ws.run("wb-status")
    broken_deep = ws.run("wb-status", "--deep")
    assert "1 integrated slices [merged -> feat-integration]" in broken_fast
    assert "integrated slices [merged -> feat-integration]" not in broken_deep
    rec_broken = next(ln for ln in broken_deep.splitlines() if "Orca reconciled-hash-slice" in ln)
    assert "MANIFEST GAP" in rec_broken
    assert reconciled_slice.is_dir()


def test_sweep_guards_masked_edits_source_in_target_and_allows_pytest_cache(ws):
    (ws.target / ".gitignore").write_text(
        "target/\nsrc/target/\n.pytest_cache/\n.env*\ndist/\nrelease/\n__pycache__/\n*.pyc\n"
    )
    ws.git("add", ".gitignore", cwd=ws.target)
    ws.git("commit", "-qm", "ignore-caches", cwd=ws.target)
    ws.git("tag", "cache-base", cwd=ws.target)
    ws.commit("third")

    masked_wt = ws.add("masked-edit", "cache-base")
    (masked_wt / "file").write_text("precious hidden edit\n")
    ws.git("update-index", "--assume-unchanged", "file", cwd=masked_wt)

    src_tgt_wt = ws.add("src-target-gen", "cache-base")
    (src_tgt_wt / "src/target").mkdir(parents=True)
    (src_tgt_wt / "src/target/generated.rs").write_text("pub const X: i32 = 1;\n")

    root_tgt_src_wt = ws.add("root-target-src", "cache-base")
    (root_tgt_src_wt / "target").mkdir(parents=True)
    (root_tgt_src_wt / "target/generated.rs").write_text("pub const Y: i32 = 2;\n")

    pytest_cache_wt = ws.add("clean-pytest-cache", "cache-base")
    (pytest_cache_wt / ".pytest_cache/v/cache").mkdir(parents=True)
    (pytest_cache_wt / ".pytest_cache/README.md").write_text("# pytest cache\n")
    (pytest_cache_wt / ".pytest_cache/CACHEDIR.TAG").write_text("Signature: 8a477f597d28d172789f06886806bc55\n")
    (pytest_cache_wt / ".pytest_cache/.gitignore").write_text("*\n")
    (pytest_cache_wt / ".pytest_cache/v/cache/nodeids").write_text("[]\n")
    (pytest_cache_wt / "target/debug/incremental/demo-0dw22nyug9s2o/s-hpksp1mmw5-03tozcf-4p7lpo60").mkdir(parents=True)
    (pytest_cache_wt / "target/debug/incremental/demo-0dw22nyug9s2o/s-hpksp1mmw5-03tozcf.lock").write_bytes(b"")
    (pytest_cache_wt / "target/debug/incremental/demo-0dw22nyug9s2o/s-hpksp1mmw5-03tozcf-4p7lpo60/dep-graph.bin").write_bytes(b"inc")
    (pytest_cache_wt / "target/debug/build/demo-0123456789abcdef/out").mkdir(parents=True)
    (pytest_cache_wt / "target/debug/build/demo-0123456789abcdef/out/bindings.h").write_text("// ok\n")
    (pytest_cache_wt / "target/debug/build/demo/6260b5482931703a/fingerprint").mkdir(parents=True)
    (pytest_cache_wt / "target/debug/build/demo/6260b5482931703a/fingerprint/output-lib-demo").write_bytes(b"ok")
    (pytest_cache_wt / "target/debug/build/demo/6260b5482931703a/out").mkdir(parents=True)
    (pytest_cache_wt / "target/debug/build/demo/6260b5482931703a/out/libdemo-6260b5482931703a.rlib").write_bytes(b"ok")

    fake_build_wt = ws.add("fake-build-draft", "cache-base")
    (fake_build_wt / "target/debug/build/my-draft/out").mkdir(parents=True)
    (fake_build_wt / "target/debug/build/my-draft/out/source.rs").write_text("pub fn keep() {}\n")

    fake_fp_wt = ws.add("fake-fp-draft", "cache-base")
    (fake_fp_wt / "target/debug/.fingerprint/notes").mkdir(parents=True)
    (fake_fp_wt / "target/debug/.fingerprint/notes/draft.json").write_text('{"keep":true}\n')

    fake_fp_rs_wt = ws.add("fake-fp-rs-draft", "cache-base")
    (fake_fp_rs_wt / "target/debug/.fingerprint/demo-0123456789abcdef").mkdir(parents=True)
    (fake_fp_rs_wt / "target/debug/.fingerprint/demo-0123456789abcdef/lib-draft.rs").write_text("pub fn keep() {}\n")

    draft_lock_wt = ws.add("draft-cargo-lock", "cache-base")
    (draft_lock_wt / "target/debug/drafts").mkdir(parents=True)
    (draft_lock_wt / "target/debug/drafts/Cargo.lock").write_text("# precious draft lockfile\n")

    draft_doc_png_wt = ws.add("draft-doc-png", "cache-base")
    (draft_doc_png_wt / "target/debug/drafts/doc").mkdir(parents=True)
    (draft_doc_png_wt / "target/debug/drafts/doc/logo.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    bad_pytest_cache_wt = ws.add("bad-pytest-cache", "cache-base")
    (bad_pytest_cache_wt / ".pytest_cache").mkdir(parents=True)
    (bad_pytest_cache_wt / ".pytest_cache/backup.bin").write_bytes(b"user-backup")

    nested_draft_wt = ws.add("nested-debug-draft", "cache-base")
    (nested_draft_wt / "target/debug/backups").mkdir(parents=True)
    (nested_draft_wt / "target/debug/backups/draft").write_text("keep me\n")

    out = ws.sweep("--all-integrated")
    assert masked_wt.exists() and (masked_wt / "file").read_text() == "precious hidden edit\n"
    assert src_tgt_wt.exists() and root_tgt_src_wt.exists()
    assert bad_pytest_cache_wt.exists() and nested_draft_wt.exists()
    assert fake_build_wt.exists() and fake_fp_wt.exists() and fake_fp_rs_wt.exists()
    assert draft_lock_wt.exists() and draft_doc_png_wt.exists()
    assert not pytest_cache_wt.exists() and "clean-pytest-cache" in out
    assert "masked" in ws.sweep("--candidates", "masked-edit", success=False)
    assert masked_wt.exists()

    # Ambiguous tag sharing integration branch short name is rejected unless qualified!
    ws.git("tag", "feat-integration", "cache-base")
    assert "ambiguous" in ws.sweep("--all-integrated", success=False)
    ws.git("tag", "-d", "feat-integration")

    # Unknown binary/backup/draft files in Cargo `target/` AND `target/` in non-Cargo checkouts are preserved!
    for idx_u, rel_u in enumerate(("target/backup.bin", "target/save.dat", "target/design.blend2", "target/draft")):
        u_wt = ws.add(f"unknown-tgt-{idx_u}", "cache-base")
        p_u = u_wt / rel_u
        p_u.parent.mkdir(parents=True, exist_ok=True)
        p_u.write_bytes(b"precious-user-bytes")

    # Active rebase state (`rebase-merge` in worktree gitdir) blocks removal!
    rebase_wt = ws.add("paused-rebase", "cache-base")
    rb_gitdir = ws.git("rev-parse", "--git-dir", cwd=rebase_wt)
    (rebase_wt / rb_gitdir / "rebase-merge").mkdir(parents=True, exist_ok=True)

    ws.sweep("--all-integrated")
    for idx_u in range(4):
        assert (ws.root / f"unknown-tgt-{idx_u}").exists()
    assert rebase_wt.exists()
    assert "active git operation" in ws.sweep("--candidates", "paused-rebase", success=False)

    # `refs/replace` fabricating ancestry on a divergent branch blocks the entire sweep!
    div_wt = ws.add("divergent-branch", "cache-base")
    (div_wt / "unmerged.txt").write_text("do not lose\n")
    ws.git("add", "unmerged.txt", cwd=div_wt)
    ws.git("commit", "-qm", "divergent work", cwd=div_wt)
    div_oid = ws.git("rev-parse", "HEAD", cwd=div_wt)
    tgt_oid = ws.git("rev-parse", "feat-integration")
    fake_merge = ws.git("commit-tree", f"{tgt_oid}^{{tree}}", "-p", tgt_oid, "-p", div_oid, "-m", "fake-merge")
    ws.git("replace", tgt_oid, fake_merge)
    ws.git("merge-base", "--is-ancestor", div_oid, tgt_oid)
    assert "replacement refs" in ws.sweep("--candidates", "divergent-branch", "--delete-branch", success=False)
    assert div_wt.exists()
    ws.git("replace", "-d", tgt_oid)

    # Non-Cargo checkout (without Cargo.toml) refuses to treat root `target/` as disposable!
    ws.git("rm", "-q", "Cargo.toml", cwd=ws.target)
    ws.git("commit", "-qm", "remove-cargo-toml", cwd=ws.target)
    ws.git("tag", "non-cargo-base", cwd=ws.target)
    ws.commit("fourth-non-cargo")
    non_cargo_wt = ws.add("non-cargo-target", "non-cargo-base")
    (non_cargo_wt / "target/debug/deps").mkdir(parents=True)
    (non_cargo_wt / "target/debug/deps/libdemo.rlib").write_bytes(b"not-cargo-repo")
    ws.sweep("--all-integrated")
    assert non_cargo_wt.exists()
