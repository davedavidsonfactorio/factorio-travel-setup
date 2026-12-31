"""Binary GLB inspection and transactional manifest synchronization."""
import hashlib
import json
from pathlib import Path
import struct
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
SYNC = ROOT / "bin/wb-manifest-sync"
CHECK = ROOT / "bin/wb-glb-check"
OLD = "assets/r33_phase1_glb_manifest.json"
OWNER = "assets/r34_monumental_glb_manifest.json"
GLB = "assets/glb/keystone.glb"
PINS = "assets/SHA256SUMS.pinned"
CITADEL = "assets/glb/citadel.glb"
ORDER = f"{Path(OWNER).name},{Path(OLD).name}"


def glb(x=1, triangles=1, color=5126, edit=None, bad_color=False):
    data = bytearray()
    accessors, views = [], []

    def stream(values, width, component=5126):
        data.extend(bytes(-len(data) % 4))
        fmt = {5121: "B", 5123: "H", 5126: "f"}[component]
        raw = struct.pack("<" + fmt * len(values), *values)
        views.append(dict(buffer=0, byteOffset=len(data), byteLength=len(raw)))
        data.extend(raw)
        accessors.append(dict(bufferView=len(views)-1, componentType=component,
                              count=len(values)//width, type=f"VEC{width}" if width > 1 else "SCALAR"))
        return len(accessors)-1

    peak = {5121: 255, 5123: 65535, 5126: 1}[color]
    attrs = dict(POSITION=stream([0, 0, 0, x, 0, 0, 0, 1, 0], 3),
                 NORMAL=stream([0, 0, 1]*3, 3),
                 TEXCOORD_0=stream([0, 0, 1, 0, 0, 1], 2),
                 TANGENT=stream([1, 0, 0, 1]*3, 4),
                 COLOR_0=stream([0, 0, 0, peak, 0, 0, peak, 0,
                                 float("inf") if bad_color else 0], 3, color))
    accessors[0].update(min=[0, 0, 0], max=[x, 1, 0])
    accessors[-1]["normalized"] = color != 5126
    prim = dict(attributes=attrs, indices=stream([0, 1, 2]*triangles, 1, 5123))
    doc = dict(asset={"version": "2.0"}, buffers=[dict(byteLength=len(data))],
               scene=0, scenes=[dict(nodes=[0])], accessors=accessors, bufferViews=views,
               meshes=[dict(primitives=[prim])],
               nodes=[dict(translation=[1, 0, 0], children=[1]),
                      dict(mesh=0, name="Keystone_Drum", scale=[2, 1, 1])])
    if edit:
        edit(doc)
    header = json.dumps(doc).encode()
    header += b" " * (-len(header) % 4)
    data.extend(bytes(-len(data) % 4))
    return (struct.pack("<4sIII4s", b"glTF", 2, 28+len(header)+len(data), len(header), b"JSON")
            + header + struct.pack("<I4s", len(data), b"BIN\0") + data)


@pytest.mark.parametrize("component", [5126, 5121, 5123])
def test_glb_streams(component):
    from wbmanifest import inspect_glb
    info = inspect_glb(glb(color=component), require_trim_streams=True)
    assert info.triangles == 1
    assert info.node_triangles == {"Keystone_Drum": 1}
    assert info.cavity_range == (0, 1)
    assert info.world_matrices["Keystone_Drum"][12] == 1


def test_glb_structural_errors_and_cli(tmp_path):
    from wbmanifest import inspect_glb
    path = tmp_path / "mesh.glb"
    path.write_bytes(glb())
    result = subprocess.run([CHECK, path, "--trim", "--budgets", "--reject-preview"],
                            text=True, capture_output=True)
    assert result.returncode == 0, result.stderr
    assert "1 tris" in result.stdout and "cavity" in result.stdout
    assert subprocess.run([CHECK, path, "--max-triangles", "0"]).returncode
    for data in (glb()[:10], glb()[:-4], glb(bad_color=True),
                 glb(edit=lambda d: d["buffers"][0].update(uri="evil.bin")),
                 glb(edit=lambda d: d.update(wb_fast_dev_preview=True)),
                 glb(edit=lambda d: d["nodes"][1].update(children=[0])),
                 glb(edit=lambda d: d["accessors"][0].update(count=100)),
                 glb(edit=lambda d: d.update(abc=1, xyz=2)).replace(b'"xyz"', b'"abc"')):
        with pytest.raises(ValueError):
            inspect_glb(data)


def git(repo, *args):
    return subprocess.check_output(["git", "-C", repo, *args])


def commit(repo):
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "snapshot")


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def save(path, doc):
    path.write_text(json.dumps(doc, indent=2) + "\n")


def pin(repo, *paths):
    (repo/PINS).write_text("".join(f"{sha(repo/p)}  {p.removeprefix('assets/')}\n" for p in paths))


def sync(repo, *args, error=None):
    result = subprocess.run([SYNC, "--repo", repo, *args], text=True, capture_output=True)
    if error is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode and error in result.stderr, result.stderr
        assert "Traceback" not in result.stderr


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    git(tmp_path, "config", "user.name", "Tests")
    git(tmp_path, "config", "user.email", "test@example.org")
    (tmp_path/"assets/glb").mkdir(parents=True)
    (tmp_path/CITADEL).write_bytes(glb())
    pin(tmp_path, CITADEL)
    commit(tmp_path)
    return tmp_path


@pytest.fixture
def shared(repo):
    (repo/GLB).write_bytes(glb())
    entry = dict(path=GLB, triangles=1, node_triangles={"Keystone_Drum": 1},
                 sha256=sha(repo/GLB), occupancy={"layers": [0]}, occupancy_sha256="b"*64,
                 bounds=[[0, 0, 0], [1.0000000000000002, 1.0, 0]], pivots={"Keystone_Drum": [0]*3})
    save(repo/OWNER, dict(files=[entry], occupancy_grid_spacing=1))
    stale = dict(entry, triangles=7120, node_triangles={"Keystone_Bell": 7120}, bounds=[])
    save(repo/OLD, dict(files=[stale], occupancy_grid_spacing=1, placements=["old"]))
    pin(repo, OLD, OWNER, CITADEL, GLB)
    commit(repo)
    return repo


def test_reconcile_one_pass(shared):
    import wbverify
    sync(shared, "--write", "--reconcile-shared", error="precedence")
    sync(shared, "--precedence", ORDER, "--check", error="stale")
    sync(shared, "--precedence", ORDER, "--write", "--reconcile-shared")
    old = json.loads((shared/OLD).read_bytes())
    assert old["placements"] == ["old"]
    assert old["files"] == json.loads((shared/OWNER).read_bytes())["files"]
    assert sha(shared/OLD) in (shared/PINS).read_text()
    sync(shared, "--check-working-tree")
    commit(shared)
    sync(shared, "--check")
    report = wbverify.verify_committed_tree_manifests(str(shared), verify_hashes=True)
    assert report["ok"], report


def test_stale_producer_and_grid(shared):
    (shared/".wb.toml").write_text(f'[manifests]\nprecedence = ["{OWNER}", "{OLD}"]\n')
    before = [(shared/p).read_bytes() for p in (OLD, PINS)]
    (shared/GLB).write_bytes(glb(x=2))
    sync(shared, "--write", "--paths", GLB, error="Blender")
    assert before == [(shared/p).read_bytes() for p in (OLD, PINS)]
    (shared/GLB).write_bytes(glb())
    save(shared/OLD, dict(json.loads((shared/OLD).read_bytes()), occupancy_grid_spacing=2))
    sync(shared, "--write", "--reconcile-shared", error="occupancy")


def test_pin_only_dirty_and_partial(repo):
    (repo/".wb.toml").write_text('[manifests.pin_only_budgets]\n'
                               f'"{CITADEL}" = {{ max_triangles = 1, require_trim_streams = true }}\n')
    commit(repo)
    for data, error in [(glb()[:-4], "GLB"), (glb(triangles=2), "budget"),
                        (glb(edit=lambda d: d["asset"].update(extras={"wb_fast_dev_preview": True})),
                         "preview")]:
        (repo/CITADEL).write_bytes(data)
        sync(repo)
        sync(repo, "--check-working-tree", error=error)
        sync(repo, "--write", "--paths", CITADEL, error=error)
    (repo/CITADEL).write_bytes(glb(x=3))
    pins = repo/PINS
    pins.write_text(pins.read_text()+"# staged\n")
    git(repo, "add", PINS, CITADEL)
    pins.write_text(pins.read_text()+"# dirty\n")
    sync(repo, "--write", "--paths", CITADEL, error="partially staged")
    sync(repo, "--write", "--staged", error="unstaged")


def test_index_rollback_then_success(repo, monkeypatch):
    import wbmanifest
    (repo/CITADEL).write_bytes(glb(x=4))
    git(repo, "add", CITADEL)
    digest = sha(repo/CITADEL)
    (repo/CITADEL).write_bytes(glb(x=5))
    before = (repo/PINS).read_bytes(), (repo/".git/index").read_bytes()
    real = subprocess.run
    injected = []

    def fail_after_update(cmd, **kwargs):
        result = real(cmd, **kwargs)
        if "update-index" in cmd:
            assert result.returncode == 0
            assert digest in (repo/PINS).read_text()
            injected.append(True)
            raise OSError("injected failure")
        return result

    with monkeypatch.context() as patch:
        patch.setattr(subprocess, "run", fail_after_update)
        assert wbmanifest.main(["--repo", str(repo), "--write", "--staged"]) != 0
    assert injected
    assert before == ((repo/PINS).read_bytes(), (repo/".git/index").read_bytes())
    sync(repo, "--write", "--staged")
    assert digest in (repo/PINS).read_text()
    assert git(repo, "show", ":"+PINS) == (repo/PINS).read_bytes()


def test_assets_map_archive_and_unrelated_drift(repo):
    inventory = "assets/glb/biogenesis_glb_manifest.json"
    archive = "assets/ARCHIVE_MANIFEST.json"
    old = sha(repo/CITADEL)
    size = (repo/CITADEL).stat().st_size
    row = dict(glb_file="glb/citadel.glb", triangle_count=1, triangle_budget=3,
               nodes=[{"name": "Keystone_Drum"}], glb_bytes=size, sha256=old)
    save(repo/inventory, dict(schema_version="2.1", assets={}, showcase_assets={"citadel": row}))
    save(repo/archive, dict(assets=[dict(path="glb/citadel.glb", sha256=old, bytes=size)],
                            total_bytes=size, files=["glb/citadel.glb"]))
    other = "assets/other"
    (repo/other).write_bytes(b"other")
    pin(repo, CITADEL, inventory, archive, other)
    commit(repo)
    sync(repo, "--check")
    (repo/CITADEL).write_bytes(glb(triangles=2))
    (repo/other).write_bytes(b"drift")
    before = [(repo/p).read_bytes() for p in (PINS, inventory, archive)]
    sync(repo, "--write", "--paths", CITADEL, error="other")
    assert before == [(repo/p).read_bytes() for p in (PINS, inventory, archive)]
    git(repo, "restore", other)
    sync(repo, "--write", "--paths", CITADEL)
    assert json.loads((repo/inventory).read_bytes())["showcase_assets"]["citadel"]["triangle_count"] == 2
    assert json.loads((repo/archive).read_bytes())["total_bytes"] == (repo/CITADEL).stat().st_size
    sync(repo, "--check-working-tree")
    (repo/CITADEL).write_bytes(glb(triangles=4))
    sync(repo, "--write", "--paths", CITADEL, error="budget")


def test_add_new_uses_index(repo):
    unpinned_existing = "assets/unpinned_notes.txt"
    (repo/unpinned_existing).write_text("v1\n")
    commit(repo)
    (repo/unpinned_existing).write_text("v2\n")
    (repo/GLB).write_bytes(glb())
    git(repo, "add", GLB, unpinned_existing)
    (repo/GLB).write_bytes(b"bad")
    sync(repo, "--write", "--staged", "--add-new")
    staged_pins = git(repo, "show", ":"+PINS)
    assert b"glb/keystone.glb" in staged_pins
    assert b"unpinned_notes.txt" not in staged_pins
    sync(repo, "--check-working-tree", error="GLB")


def test_missing_trim_and_default_budget(repo):
    (repo/".wb.toml").write_text("[manifests]\ndefault_max_triangles = 1\n")
    (repo/CITADEL).write_bytes(glb(triangles=2))
    pin(repo, CITADEL)
    commit(repo)
    sync(repo, "--check", error="budget")
    (repo/".wb.toml").write_text('[manifests.pin_only_budgets]\n'
                                f'"{CITADEL}" = {{ max_triangles = 2, require_trim_streams = true }}\n')
    (repo/CITADEL).write_bytes(glb(edit=lambda d: d["meshes"][0]["primitives"][0]["attributes"].pop("NORMAL")))
    sync(repo, "--check-working-tree", error="NORMAL")


def test_owner_counts_and_names_must_match(shared):
    for changes in (dict(triangles=2), dict(node_triangles={"Keystone_Bell": 1})):
        doc = json.loads(git(shared, "show", "HEAD:"+OWNER))
        doc["files"][0].update(changes)
        save(shared/OWNER, doc)
        sync(shared, "--write", "--reconcile-shared", "--precedence", ORDER, error="triangles")
    assert (shared/OLD).read_bytes() == git(shared, "show", "HEAD:"+OLD)


def test_matrix_nonindexed_and_instanced():
    from wbmanifest import inspect_glb

    def edit(doc):
        doc["meshes"][0]["primitives"][0].pop("indices")
        doc["nodes"][0].update(rotation=[0, 0, 1, 0], children=[1, 2])
        doc["nodes"].append(dict(name="Copy", mesh=0,
                                 matrix=[1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0, 2, 0, 0, 1]))

    info = inspect_glb(glb(edit=edit))
    assert info.triangles == 2 and info.world_matrices["Copy"][12] == -1


def test_reconcile_does_not_absorb_existing_pin_drift(shared):
    old = shared/OLD
    old.write_text(old.read_text()+"\n")
    before = old.read_bytes()
    sync(shared, "--write", "--reconcile-shared", "--precedence", ORDER, error="sha256")
    assert old.read_bytes() == before
    git(shared, "checkout", "--", OLD)
    # Even an unpinned subordinate manifest with a hand-edited row field refuses --reconcile-shared byte-for-byte!
    pin(shared, OWNER, CITADEL, GLB)
    old_doc = json.loads(old.read_bytes())
    old_doc["files"][0]["triangles"] = 999
    save(old, old_doc)
    commit(shared)
    old_dirty = json.loads(old.read_bytes())
    old_dirty["files"][0]["hand_added"] = "keep-me"
    save(old, old_dirty)
    unpinned_before = old.read_bytes()
    sync(shared, "--write", "--reconcile-shared", "--precedence", ORDER, error="subordinate producer")
    assert old.read_bytes() == unpinned_before


def test_staged_multi_manifest_rollback(shared, monkeypatch):
    import wbmanifest

    (shared/GLB).write_bytes(glb(x=2))
    doc = json.loads((shared/OWNER).read_bytes())
    doc["files"][0]["sha256"] = sha(shared/GLB)
    save(shared/OWNER, doc)
    git(shared, "add", GLB, OWNER)
    original = {p: (shared/p).read_bytes() for p in (OLD, OWNER, PINS, ".git/index")}
    real = wbmanifest._replace
    calls = []

    def interrupted(path, data, mode):
        calls.append(path)
        if path == shared/PINS:
            raise OSError("second file failed")
        real(path, data, mode)

    with monkeypatch.context() as patch:
        patch.setattr(wbmanifest, "_replace", interrupted)
        assert wbmanifest.main(["--repo", str(shared), "--write", "--staged", "--precedence", ORDER])
    assert calls == [shared/OLD, shared/PINS, shared/OLD]
    assert all((shared/p).read_bytes() == data for p, data in original.items())
    sync(shared, "--write", "--staged", "--precedence", ORDER)
    for path in (PINS, OLD, OWNER):
        assert git(shared, "show", ":"+path) == (shared/path).read_bytes()
    sync(shared, "--check-working-tree")


def test_rollback_preserves_concurrent_external_edit_and_blocks_unapproved_pin_drift(shared, monkeypatch):
    import wbmanifest

    # 1. Unchanged GLB with unrelated producer drift is rejected by --write --paths GLB.
    doc_drift = json.loads((shared/OWNER).read_bytes())
    doc_drift["placements"] = ["unrelated-edit"]
    save(shared/OWNER, doc_drift)
    sync(shared, "--write", "--paths", GLB, "--precedence", ORDER, error="drift")
    git(shared, "checkout", "--", OWNER)

    # 1a. Legitimately regenerated OWNER + updated GLB still refuses pre-existing subordinate OLD row/whitespace drift byte-for-byte.
    (shared/GLB).write_bytes(glb(x=6))
    owner_regen = json.loads((shared/OWNER).read_bytes())
    owner_regen["files"][0]["sha256"] = sha(shared/GLB)
    save(shared/OWNER, owner_regen)
    old_hand_edit = json.loads((shared/OLD).read_bytes())
    old_hand_edit["files"][0]["hand_note"] = "preserve-me"
    save(shared/OLD, old_hand_edit)
    snap_sub = {p: (shared/p).read_bytes() for p in (OLD, OWNER, PINS)}
    sync(shared, "--write", "--paths", GLB, "--precedence", ORDER, error="subordinate producer drift")
    assert all((shared/p).read_bytes() == b for p, b in snap_sub.items())
    # Even staging all three (GLB + OWNER + hand-edited OLD) must refuse and leave disk + index intact!
    git(shared, "add", GLB, OWNER, OLD)
    snap_staged = {p: (shared/p).read_bytes() for p in (OLD, OWNER, PINS, ".git/index")}
    sync(shared, "--write", "--staged", "--precedence", ORDER, error="subordinate producer drift")
    assert all((shared/p).read_bytes() == b for p, b in snap_staged.items())
    git(shared, "reset", "-q", "HEAD")
    git(shared, "checkout", "--", OLD, OWNER, GLB)

    # 1a-multi: Two approved GLBs in the same OWNER producer regenerate and sync cleanly in one pass.
    owner_two = json.loads((shared/OWNER).read_bytes())
    cit_row = dict(owner_two["files"][0], path=CITADEL, sha256=sha(shared/CITADEL))
    owner_two["files"].append(cit_row)
    save(shared/OWNER, owner_two)
    pin(shared, OLD, OWNER, CITADEL, GLB)
    commit(shared)
    (shared/GLB).write_bytes(glb(x=9))
    (shared/CITADEL).write_bytes(glb(x=10))
    owner_two["files"][0]["sha256"] = sha(shared/GLB)
    owner_two["files"][1]["sha256"] = sha(shared/CITADEL)
    save(shared/OWNER, owner_two)
    sync(shared, "--write", "--paths", GLB, CITADEL, "--precedence", ORDER)
    sync(shared, "--check-working-tree")
    commit(shared)
    # Mixed changed/unchanged two-GLB --paths rejects manual metadata edits on the unchanged GLB!
    (shared/GLB).write_bytes(glb(x=12))
    mixed_doc = json.loads((shared/OWNER).read_bytes())
    mixed_doc["files"][0]["sha256"] = sha(shared/GLB)
    mixed_doc["files"][1]["pivots"] = {"Keystone_Drum": [9, 9, 9]}
    save(shared/OWNER, mixed_doc)
    sync(shared, "--write", "--paths", GLB, CITADEL, "--precedence", ORDER, error="without approved asset digest change")
    git(shared, "checkout", "--", OWNER, GLB)

    # 1a-ignored: Staged deletion replaced on disk by a gitignored asset fails working-tree check/sync.
    (shared/".gitignore").write_text("assets/glb/citadel.glb\n")
    git(shared, "rm", "--cached", "-q", CITADEL)
    (shared/CITADEL).write_bytes(glb(x=11))
    sync(shared, "--check-working-tree", error="gitignored")
    git(shared, "reset", "-q", "HEAD")
    (shared/".gitignore").unlink()
    git(shared, "checkout", "--", CITADEL)

    # 1b. Staging GLB+OWNER alone refuses to bless unrelated pre-existing unstaged drift in OLD.
    (shared/OLD).write_text((shared/OLD).read_text() + "\n")
    (shared/GLB).write_bytes(glb(x=7))
    doc0 = json.loads((shared/OWNER).read_bytes())
    doc0["files"][0]["sha256"] = sha(shared/GLB)
    save(shared/OWNER, doc0)
    git(shared, "add", GLB, OWNER)
    sync(shared, "--write", "--staged", "--precedence", ORDER, error="unstaged manifest edits")
    git(shared, "reset", "-q", "HEAD")
    git(shared, "checkout", "--", OLD, OWNER, GLB)

    # 2. Concurrent external edit to an already-written manifest during rollback is preserved rather than clobbered.
    (shared/GLB).write_bytes(glb(x=8))
    doc = json.loads((shared/OWNER).read_bytes())
    doc["files"][0]["sha256"] = sha(shared/GLB)
    save(shared/OWNER, doc)
    git(shared, "add", GLB, OWNER)
    real = wbmanifest._replace

    def concurrent_on_second(path, data, mode):
        if path == shared/PINS:
            (shared/OLD).write_bytes(b'{"concurrent_user_edit": true}\n')
            raise OSError("pins write failed")
        real(path, data, mode)

    with monkeypatch.context() as patch:
        patch.setattr(wbmanifest, "_replace", concurrent_on_second)
        assert wbmanifest.main(["--repo", str(shared), "--write", "--staged", "--precedence", ORDER])
    assert (shared/OLD).read_bytes() == b'{"concurrent_user_edit": true}\n'

