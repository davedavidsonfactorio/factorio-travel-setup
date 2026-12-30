"""Workbench integration tests for verify and manifests."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from _wb_test_helpers import (
    AGY_STUB,
    NL,
    REAL_GIT,
    REPO,
    _ec,
    _env,
    _g,
    _gac,
    _lbin,
    _load_script,
    _run_ok,
    _run_t,
    _stub,
)

pytestmark = pytest.mark.usefixtures("_isolate_in_process_tools")


def test_w2_pre_push_hook_chaining_review_gate_and_committed_tree_manifests(
    tmp_path: Path, clone_installed_home
):
    tp = tmp_path
    import hashlib

    env = _env(tp)
    clone_installed_home(tmp_path)
    cr = _lbin(tp, "cross-review")
    i = _lbin(tp, "wb-git-pre-push")
    l = _lbin(tp, "wb-verify")
    assert Path(i).is_file()
    assert Path(l).is_file()
    _stub(
        tp / ".local/bin" / "codex",
        "#!/bin/sh\ncat >/dev/null\necho 'Verdict: OK\nClean.'\n",
    )
    _stub(tp / ".local/bin" / "agy", AGY_STUB)

    def _init_repo_pair(name: str, custom_hooks_dir: Path | None = None):
        b = tp / f"{name}-origin.git"
        a = tp / "code" / name
        a.mkdir(parents=True)
        _run_ok(["git", "init", "-q", "--bare", "-b", "main", str(b)], env)
        _g("git", str(a), env, "init", "-q", "-b", "main")
        _g("git", str(a), env, "config", "user.email", "t@e.c")
        _g("git", str(a), env, "config", "user.name", "T")
        _g("git", str(a), env, "remote", "add", "origin", str(b))
        if custom_hooks_dir is not None:
            custom_hooks_dir.mkdir(parents=True, exist_ok=True)
            _g("git", str(a), env, "config", "core.hooksPath", str(custom_hooks_dir))
        (a / "lib.rs").write_text("pub fn v() -> u32 { 1 }\n")
        _g("git", str(a), env, "add", ".")
        _g("git", str(a), env, "commit", "-q", "-m", "seed")
        _g("git", str(a), dict(env, REVIEW_SKIP="seed"), "push", "-q", "-u", "origin", "main")
        return a, b

    j = tp / "custom-git-hooks"
    repo, C = _init_repo_pair("litho", custom_hooks_dir=j)
    b = tp / "chained-hook.json"
    _stub(
        j / "pre-push",
        NL.join(
            [
                "#!/usr/bin/env python3",
                "import json, os, sys",
                "stdin_data = sys.stdin.read()",
                "log = os.environ.get('CHAIN_LOG')",
                "if log:",
                "    open(log, 'w', encoding='utf-8').write(json.dumps({'argv': sys.argv[1:], 'stdin': stdin_data}))",
                "sys.exit(int(os.environ.get('CHAIN_EXIT', '0')))",
                "",
            ]
        ),
    )
    for _ in range(2):
        ri = _run_t([i, "install", "--repo", str(repo)], env)
        assert ri.returncode == 0
    wt = tp / "orca-wt" / "r33-ramp"
    wt.parent.mkdir(parents=True, exist_ok=True)
    _g("git", str(repo), env, "worktree", "add", "-q", "-b", "topic/ramp", str(wt), "main")
    (wt / "lib.rs").write_text("pub fn v() -> u32 { 2 }\n")
    _g("git", str(wt), env, "add", "lib.rs")
    _g("git", str(wt), env, "commit", "-q", "-m", "bump v")
    m = _run_t(
        ["git", "-C", str(wt), "push", "origin", "topic/ramp:main"], dict(env, CHAIN_LOG=str(b))
    )
    assert m.returncode != 0
    assert "cross-review" in (m.stderr + m.stdout)
    w = _run_t(
        ["git", "-C", str(wt), "push", "origin", "topic/ramp:refs/heads/topic/ramp"],
        dict(env, CHAIN_LOG=str(b)),
    )
    assert w.returncode == 0
    g = json.loads(b.read_text())
    assert g["argv"][0] == "origin"
    assert "refs/heads/topic/ramp" in g["stdin"]
    o = _run_t(
        ["git", "-C", str(wt), "push", "origin", ":refs/heads/topic/ramp"],
        dict(env, CHAIN_LOG=str(b), CHAIN_EXIT="7"),
    )
    assert o.returncode != 0
    B = _run_t(
        [cr, "--kind", "code", "--goal", "bump v", "--repo", str(wt), "--diff", "main...HEAD"], env
    )
    assert B.returncode == 0
    _g("git", str(repo), env, "merge", "--ff-only", "-q", "topic/ramp")
    b.unlink(missing_ok=True)
    y = _run_t(
        [
            "git",
            "-C",
            str(repo),
            "push",
            "origin",
            "topic/ramp:refs/heads/topic/ramp-v2",
            "main:refs/heads/main",
        ],
        dict(env, CHAIN_LOG=str(b)),
    )
    assert y.returncode == 0
    n = json.loads(b.read_text())
    assert len([ln for ln in n["stdin"].splitlines() if ln.strip()]) == 2
    e = tp / "vault"
    u = tp / "vault-origin.git"
    _run_ok(["git", "init", "-q", "--bare", "-b", "main", str(u)], env)
    _g("git", str(e), env, "init", "-q", "-b", "main")
    _g("git", str(e), env, "config", "user.email", "t@e.c")
    _g("git", str(e), env, "config", "user.name", "T")
    _g("git", str(e), env, "remote", "add", "origin", str(u))
    (e / "Notes.md").write_text("# Clean vault note\n")
    _g("git", str(e), env, "add", "-A")
    _g("git", str(e), env, "commit", "-q", "-m", "vault note")
    pv = _run_t(["git", "-C", str(e), "push", "origin", "main"], env)
    assert pv.returncode == 0
    (e / "SHA256SUMS.pinned").write_text("a" * 64 + "  missing_in_vault.bin\n")
    _g("git", str(e), env, "add", "SHA256SUMS.pinned")
    _g("git", str(e), env, "commit", "-q", "-m", "broken vault manifest")
    assert _run_t(["git", "-C", str(e), "push", "origin", "main"], env).returncode != 0
    a, A = _init_repo_pair("assets-game")
    (a / ".gitignore").write_text("/assets/glb/*.glb\n")
    (a / "assets" / "glb").mkdir(parents=True)
    f = b"glTF\x02\x00\x00\x00\x0c\x00\x00\x00"
    h = hashlib.sha256(f).hexdigest()
    d = a / "assets" / "glb" / "r29_step_ramp_belt.glb"
    d.write_bytes(f)
    (a / "assets" / "SHA256SUMS.pinned").write_text(f"{h}  glb/r29_step_ramp_belt.glb\n")
    _g("git", str(a), env, "add", ".gitignore", "assets/SHA256SUMS.pinned")
    _g("git", str(a), env, "commit", "-q", "-m", "add sums without glb")
    r = _run_t(["git", "-C", str(a), "push", "origin", "main"], dict(env, REVIEW_SKIP="hotfix"))
    assert r.returncode != 0
    assert "r29_step_ramp_belt.glb" in (r.stderr + r.stdout)
    _g("git", str(a), env, "add", "-f", "assets/glb/r29_step_ramp_belt.glb")
    t = _run_t(["git", "-C", str(a), "push", "origin", "main"], dict(env, REVIEW_SKIP="hotfix"))
    assert t.returncode != 0
    _g("git", str(a), env, "reset", "-q", "HEAD", "assets/glb/r29_step_ramp_belt.glb")
    p = tp / "external.glb"
    p.write_bytes(f)
    d.unlink()
    d.symlink_to(p)
    _g("git", str(a), env, "add", "-f", "assets/glb/r29_step_ramp_belt.glb")
    _g("git", str(a), env, "commit", "-q", "-m", "commit symlink glb")
    s = _run_t(["git", "-C", str(a), "push", "origin", "main"], dict(env, REVIEW_SKIP="hotfix"))
    assert s.returncode != 0 and "symlink" in (s.stderr + s.stdout).lower()
    c = tp / "sub-glb"
    c.mkdir()
    _g("git", str(c), env, "init", "-q", "-b", "main")
    _g("git", str(c), env, "config", "user.email", "t@e.c")
    _g("git", str(c), env, "config", "user.name", "T")
    (c / "x").write_text("x")
    _g("git", str(c), env, "add", "x")
    _g("git", str(c), env, "commit", "-q", "-m", "sub")
    v = subprocess.run(
        ["git", "-C", str(c), "rev-parse", "HEAD"],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    d.unlink()
    d.write_bytes(f)
    _g("git", str(a), env, "rm", "-q", "--cached", "assets/glb/r29_step_ramp_belt.glb")
    _g("git", str(a), env, "add", "-f", "assets/glb/r29_step_ramp_belt.glb")
    _g(
        "git",
        str(a),
        env,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{v},assets/glb/gitlink_mod.glb",
    )
    (a / "assets" / "r33_glb_manifest.json").write_text(
        json.dumps({"assets": [{"path": "glb/gitlink_mod.glb"}]})
    )
    _g("git", str(a), env, "add", "assets/r33_glb_manifest.json")
    _g("git", str(a), env, "commit", "-q", "-m", "add gitlink manifest")
    k = _run_t(["git", "-C", str(a), "push", "origin", "main"], dict(env, REVIEW_SKIP="hotfix"))
    assert k.returncode != 0 and "gitlink" in (k.stderr + k.stdout).lower()
    _g("git", str(a), env, "update-index", "--force-remove", "assets/glb/gitlink_mod.glb")
    (a / "assets" / "SHA256SUMS.pinned").write_text(f"{h}  ../lib.rs\n")
    (a / "assets" / "r33_glb_manifest.json").write_text(
        json.dumps({"files": ["glb/r29_step_ramp_belt.glb"]})
    )
    _g("git", str(a), env, "add", "assets/SHA256SUMS.pinned", "assets/r33_glb_manifest.json")
    _g("git", str(a), env, "commit", "-q", "-m", "traversal sums")
    x = _run_t(["git", "-C", str(a), "push", "origin", "main"], dict(env, REVIEW_SKIP="hotfix"))
    assert x.returncode != 0
    q = a / "assets" / "glb" / "step ramp belt v2.glb"
    q.write_bytes(f)
    (a / "assets" / "SHA256SUMS.pinned").write_text(
        f"{h}  glb/r29_step_ramp_belt.glb\n{h} *glb/step ramp belt v2.glb\n",
    )
    (a / "assets" / "r33_glb_manifest.json").write_text(
        json.dumps(
            {
                "assets": [
                    {"path": "glb/r29_step_ramp_belt.glb"},
                    {"path": "glb/step ramp belt v2.glb"},
                ]
            }
        ),
    )
    _g(
        "git",
        str(a),
        env,
        "add",
        "-f",
        "assets/glb/step ramp belt v2.glb",
        "assets/SHA256SUMS.pinned",
        "assets/r33_glb_manifest.json",
    )
    _g("git", str(a), env, "commit", "-q", "-m", "commit regular glbs")
    rv = _run_t([l, "--repo", str(a)], env)
    assert rv.returncode == 0
    z = _run_t(
        ["git", "-C", str(a), "push", "origin", "HEAD:main"],
        dict(env, REVIEW_SKIP="verified asset commit"),
    )
    assert z.returncode == 0


def test_fast_w2_r43_python_hook_main_module_pickling_and_wt_enum(tmp_path):
    c = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbverify as _wbv

    f = c / "hd43"
    f.mkdir()
    g = c / "r43"
    g.mkdir()
    _stub(
        f / "pre-push.wb-chained",
        "#!/usr/bin/env python3\nimport pickle, sys\ndef top_fn(x): return x + 1\nassert pickle.loads(pickle.dumps(top_fn))(41) == 42\nsys.exit(0)\n",
    )
    assert (
        _wbv._invoke_chained_hook_preserving_basename(
            f / "pre-push.wb-chained", ["origin", "u"], b"", str(g), dict(os.environ)
        )
        == 0
    )
    d = REAL_GIT
    e = _ec(c)
    b = c / "p1-43"
    a = c / "wt2-43"
    _g(d, c, e, "init", "-q", "-b", "main", str(b))
    _g(d, b, e, "config", "user.email", "t@e.com")
    _g(d, b, e, "config", "user.name", "T")
    (b / "a").write_text("1")
    _gac(b, e, "init", ".")
    _g(d, b, e, "worktree", "add", "-q", "-b", "b2", str(a), "main")
    (a / ".githooks").mkdir()
    _stub(a / ".githooks/pre-push", "#!/bin/sh\necho SIBLING_TRACKED\n")
    _g(d, b, e, "config", "--local", "core.hooksPath", str(a / ".githooks"))
    i = _wbv._list_all_worktree_roots
    _wbv._list_all_worktree_roots = lambda rp, ce, fallback_top="": (
        [fallback_top] if fallback_top else [],
        False,
    )
    try:
        h = False
        try:
            _wbv.install_repo_pre_push_hook(b, "/bin/true")
        except RuntimeError:
            h = True
        assert h and "SIBLING_TRACKED" in (a / ".githooks/pre-push").read_text()
    finally:
        _wbv._list_all_worktree_roots = i


def test_fast_w2_r44_python_hook_mp_spawn(tmp_path):
    b = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbverify as _wbv

    a = b / "hd44"
    a.mkdir()
    c = b / "r44"
    c.mkdir()
    _stub(
        a / "pre-push",
        '#!/bin/sh\n# factorio-workbench-managed-pre-push-v1\nexec /bin/true run --invoked-hook "$0" -- "$@"\n',
    )
    _stub(
        a / "pre-push.wb-chained",
        '#!/usr/bin/env python3\nimport multiprocessing as mp, os, sys\ndef sq(v): return v * v\nif __name__ == "__main__":\n assert os.path.basename(sys.argv[0]) == "pre-push"\n ctx = mp.get_context("spawn")\n with ctx.Pool(1) as pool:\n  assert pool.apply(sq, (7,)) == 49\n sys.exit(0)\n',
    )
    assert (
        _wbv._invoke_chained_hook_preserving_basename(
            a / "pre-push.wb-chained", ["origin", "u"], b"", str(c), dict(os.environ)
        )
        == 0
    )


def test_fast_w3_w2_protected_branch_delete_and_adapter_dup_fields(tmp_path: Path):
    c = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbverify as _wbv

    a = _load_script("wbr_r47", REPO / "bin" / "wb-run")
    b = REAL_GIT
    e = _ec(c)
    r = c / "r"
    _g(b, c, e, "init", "-q", "-b", "main", str(r))
    _g(b, r, e, "config", "user.email", "t@e.com")
    _g(b, r, e, "config", "user.name", "T")
    (r / "a").write_text("1")
    _gac(r, e, "c", "a")
    ho = _run_t([b, "-C", str(r), "rev-parse", "HEAD"], e).stdout.strip()
    assert (
        _wbv.evaluate_workbench_pre_push(
            str(r),
            f"(delete) {'0' * 40} refs/heads/main {ho}\n".encode(),
            env=dict(e, REVIEW_SKIP="try"),
        )[0]
        != 0
    )
    assert (
        _wbv.evaluate_workbench_pre_push(
            str(r), f"(delete) {'0' * 40} refs/heads/feat/old {ho}\n".encode(), env=e
        )[0]
        == 0
    )
    assert (
        a.verify_adapter_records(
            "bevy-vulkan",
            a.extract_selected_adapter_records(
                'SELECTED_ADAPTER: name="RTX" device_type=DiscreteGpu device_type=Cpu backend=Vulkan'
            ),
        )[0]
        is False
    )
    assert (
        a.verify_adapter_records(
            "bevy-vulkan",
            a.extract_selected_adapter_records(
                'INFO bevy_render::renderer: AdapterInfo { name: "RTX", device_type: DiscreteGpu, device_type: Cpu, backend: Vulkan }'
            ),
        )[0]
        is False
    )


def test_fast_w2_slice(tmp_path):
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbverify as _wbv

    b, c, a = _wbv.parse_archive_manifest_strict(
        json.dumps({"assets": [{"path": "../evil.glb", "sha256": "a" * 64}]})
    )
    assert b is None and a


def test_fast_w2_r53_r54_archive_manifest_and_global_unmanaged_uninstall(tmp_path):
    tp = tmp_path
    import sys as _sys

    for sp in (str(REPO), str(REPO / "lib")):
        if sp not in _sys.path:
            _sys.path.insert(0, sp)
    import wbverify as _wbv

    sha_a = "a" * 64
    for bad_doc in (
        {
            "assets": [
                {"path": "dup.bin", "sha256": sha_a, "bytes": 1},
                {"path": "./dup.bin", "sha256": sha_a, "bytes": 1},
            ]
        },
        {"assets": [{"path": "x.bin", "sha256": sha_a, "bytes": -1}]},
        {"total_bytes": 99, "assets": [{"path": "x.bin", "sha256": sha_a, "bytes": 1}]},
        {"file_count": 2, "assets": [{"path": "x.bin", "sha256": sha_a, "bytes": 1}]},
        {"total_files": 2, "assets": [{"path": "x.bin", "sha256": sha_a, "bytes": 1}]},
        {
            "total_files": 1,
            "file_count": 2,
            "assets": [{"path": "x.bin", "sha256": sha_a, "bytes": 1}],
        },
    ):
        doc_o, _, errs_o = _wbv.parse_archive_manifest_strict(json.dumps(bad_doc))
        assert doc_o is None and errs_o
    h_un = tp / "hun53"
    e_un = _ec(h_un)
    gdir = _wbv.managed_git_hooks_dir(h_un / ".local/share/factorio-workbench")
    h_un.mkdir(parents=True, exist_ok=True)
    from _wb_test_helpers import _inproc_env

    with _inproc_env(e_un):
        _wbv.install_global_git_hooks(
            h_un, h_un / ".local/share/factorio-workbench", str(REPO / "bin/wb-git-pre-push")
        )
        (gdir / "user_custom_note.txt").write_text("KEEP_USER_HOOK_NOTE\n")
        _wbv.uninstall_global_git_hooks(
            h_un,
            h_un / ".local/share/factorio-workbench",
            {"mode": "global-hooks-path", "hooks_dir": str(gdir)},
        )
    assert (
        _run_t(
            [REAL_GIT, "config", "--file", str(h_un / ".gitconfig"), "--get", "core.hooksPath"],
            e_un,
        ).returncode
        != 0
    )
    assert (gdir / "user_custom_note.txt").read_text() == "KEEP_USER_HOOK_NOTE\n"


def test_fast_w2_r55_python_hook_startup_isolation(tmp_path):
    c = tmp_path
    import sys as _sys

    if str(REPO / "lib") not in _sys.path:
        _sys.path.insert(0, str(REPO / "lib"))
    import wbverify as _wbv

    d = c / "hd55"
    d.mkdir()
    r = c / "r55"
    (r / "multiprocessing").mkdir(parents=True)
    (r / "multiprocessing/__init__.py").write_text('raise RuntimeError("CHECKOUT_MP_HIJACK")\n')
    ok = c / "mp55.ok"
    _stub(
        d / "pre-push.wb-chained",
        f'#!/usr/bin/env python3\nimport multiprocessing as mp, pathlib\nassert "CHECKOUT_MP_HIJACK" not in pathlib.Path(mp.__file__).read_text()\npathlib.Path({str(ok)!r}).write_text("ok")\n',
    )
    assert (
        _wbv._invoke_chained_hook_preserving_basename(
            d / "pre-push.wb-chained", [], b"", str(r), None
        )
        == 0
        and ok.is_file()
    )


def test_fast_w2_w6_dict_glb_manifest_and_markdown_link_dates(tmp_path):
    c = tmp_path
    import sys as _sys

    for p in (str(REPO), str(REPO / "lib")):
        if p not in _sys.path:
            _sys.path.insert(0, p)
    import wbvault as _wbvault, wbverify as _wbv

    rg = REAL_GIT
    e = _ec(c)
    assert (
        _wbv.normalize_manifest_relpath("mesh.glb\n") is None
        and _wbv.normalize_manifest_relpath("mesh.glb\r") is None
    )
    r = c / "litho"
    _g(rg, c, e, "init", "-q", "-b", "main", str(r))
    _g(rg, r, e, "config", "user.email", "t@e.c")
    _g(rg, r, e, "config", "user.name", "T")
    gdir = r / "assets/glb"
    gdir.mkdir(parents=True)
    b1 = b"glTF_DECK_PLATE"
    b2 = b"glTF_SHOWCASE_ARCH"
    (gdir / "deck.glb").write_bytes(b1)
    (gdir / "arch.glb").write_bytes(b2)
    mdoc = {
        "schema_version": "2.0",
        "assets": {"deck": {"glb_file": "glb/deck.glb", "glb_bytes": len(b1)}},
        "showcase_assets": {"arch": {"glb_file": "glb/arch.glb", "glb_bytes": len(b2)}},
    }
    (gdir / "biogenesis_glb_manifest.json").write_text(json.dumps(mdoc))
    _gac(r, e, "ok", ".")
    res_ok = _wbv.verify_committed_tree_manifests(
        str(r), rev="HEAD", verify_hashes=True, check_disk_hashes=True
    )
    assert res_ok["ok"] is True and res_ok["assets_checked"] == 2
    mdoc_bad = json.loads(json.dumps(mdoc))
    mdoc_bad["assets"]["missing"] = {"glb_file": "glb/uncommitted.glb", "glb_bytes": 10}
    (gdir / "biogenesis_glb_manifest.json").write_text(json.dumps(mdoc_bad))
    _gac(r, e, "gap", "assets/glb/biogenesis_glb_manifest.json")
    res_gap = _wbv.verify_committed_tree_manifests(str(r), rev="HEAD", verify_hashes=False)
    assert res_gap["ok"] is False and any(
        "assets/glb/uncommitted.glb" in err for err in res_gap["errors"]
    )
    mdoc_conf = {"assets": {"deck": {"path": "glb/deck.glb", "glb_file": "glb/other.glb"}}}
    (gdir / "biogenesis_glb_manifest.json").write_text(json.dumps(mdoc_conf))
    _gac(r, e, "conf", "assets/glb/biogenesis_glb_manifest.json")
    assert (
        _wbv.verify_committed_tree_manifests(str(r), rev="HEAD", verify_hashes=False)["ok"] is False
    )
    mdoc_sz = {"assets": {"deck": {"glb_file": "glb/deck.glb", "glb_bytes": len(b1) + 99}}}
    (gdir / "biogenesis_glb_manifest.json").write_text(json.dumps(mdoc_sz))
    _gac(r, e, "bad_sz", "assets/glb/biogenesis_glb_manifest.json")
    res_sz = _wbv.verify_committed_tree_manifests(
        str(r), rev="HEAD", verify_hashes=True, check_disk_hashes=False
    )
    assert res_sz["ok"] is False and any("byte count" in err for err in res_sz["errors"])
    mdoc_fdict = {"files": {"deck": {"glb_file": "glb/deck.glb"}}}
    (gdir / "biogenesis_glb_manifest.json").write_text(json.dumps(mdoc_fdict))
    _gac(r, e, "fdict", "assets/glb/biogenesis_glb_manifest.json")
    assert (
        _wbv.verify_committed_tree_manifests(str(r), rev="HEAD", verify_hashes=False)["ok"] is False
    )
    assert (
        _wbvault._parse_start_here_blocks(["### [Audit](../Plans/2026-12-26.md)\n", "- item\n"], 1)[
            0
        ]
        is None
    )
    assert (
        _wbvault._parse_start_here_blocks(["### [[2026-12-26]]\n", "- item\n"], 1)[0]
        == "subheading"
    )
    v = c / "vault"
    (v / "Projects").mkdir(parents=True)
    (v / "Projects/Skyblock.md").write_text(
        "# Skyblock\n\n## Next session (start here)\n"
        "- **2026-12-27 | Round 33 Gate B** · [Visual audit](../Plans/Gate_(B)/2026-12-26-gate-b.md)\n"
        "- **2026-12-25 | Round 28** · [[2026-12-24-plan|Round 28 Plan]]\n\n"
        "## Concept Summary\nKeep me.\n"
    )
    rc_c, msg_c = _wbvault.compact_project(str(v), "Skyblock")
    assert (
        rc_c == 0
        and "2026-12-27" in (v / "Projects/Skyblock.md").read_text()
        and "2026-12-25" in (v / "Projects/Skyblock - History.md").read_text()
    )
