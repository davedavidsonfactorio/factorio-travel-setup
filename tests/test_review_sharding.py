"""Comprehensive unit and synthetic Git repository tests for lib/wbreview_shard.py."""

from __future__ import annotations

import ast
import hashlib
import json
import os
import subprocess
import sys
import tokenize
from pathlib import Path

import pytest
from _wb_test_helpers import REAL_GIT, REPO, _ec, _g, _gac

if str(REPO / "lib") not in sys.path:
    sys.path.insert(0, str(REPO / "lib"))

import wbreview_shard as ws

pytestmark = pytest.mark.usefixtures("_isolate_in_process_tools")


def _init_synth_repo(tmp_path: Path, name: str = "synth") -> tuple[Path, dict[str, str]]:
    env = _ec(tmp_path)
    repo = tmp_path / name
    _g(REAL_GIT, tmp_path, env, "init", "-q", "-b", "main", str(repo))
    _g(REAL_GIT, repo, env, "config", "user.email", "shard@example.test")
    _g(REAL_GIT, repo, env, "config", "user.name", "Sharder Test")
    return repo, env


def _rev_parse(repo: Path, env: dict[str, str], rev: str = "HEAD") -> str:
    res = subprocess.run(
        [REAL_GIT, "-C", str(repo), "rev-parse", rev],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return res.stdout.strip()


def _minimal_clean_glb(tag: bytes) -> bytes:
    """Create a valid glTF 2.0 binary without preview markers."""
    import struct

    doc = {
        "asset": {"version": "2.0"},
        "extras": {"tag": tag.decode("ascii")},
    }
    jbytes = json.dumps(doc, separators=(",", ":")).encode("utf-8")
    pad = (-len(jbytes)) % 4
    jbytes += b" " * pad
    total = 20 + len(jbytes)
    hdr = struct.pack("<4sIII4s", b"glTF", 2, total, len(jbytes), b"JSON")
    return hdr + jbytes


def test_constants_token_estimator_and_file_hygiene() -> None:
    assert ws.MAX_SHARD_DIFF_CHARS == 240_000
    assert ws.MAX_SHARD_EST_TOKENS == 75_000
    assert ws.PROMPT_OVERHEAD_EST_TOKENS == 12_000
    assert ws.MAX_SHARD_EST_TOKENS - ws.PROMPT_OVERHEAD_EST_TOKENS == 63_000

    assert ws.estimate_tokens("") == 0
    dense_hex = "0x1a," * 36_000  # 180,000 chars (< 240k char budget)
    assert len(dense_hex) == 180_000
    assert ws.estimate_tokens(dense_hex) > 63_000

    forbidden_private_prefix = "/" + "home" + "/"
    for rel in ("lib/wbreview_shard.py", "tests/test_review_sharding.py"):
        target = REPO / rel
        text = target.read_text(encoding="utf-8")
        assert forbidden_private_prefix not in text, f"private path prefix leaked in {rel}"
        ast.parse(text, filename=rel)
        lines_keep = text.splitlines(keepends=True)
        tokens = list(tokenize.generate_tokens(iter(lines_keep).__next__))
        semicolons = [t for t in tokens if t.type == tokenize.OP and t.string == ";"]
        assert not semicolons, f"semicolon minification forbidden in {rel}"
        overlong = [idx for idx, ln in enumerate(text.splitlines(), 1) if len(ln) > 100]
        assert not overlong, f"lines > 100 chars in {rel}: {overlong}"


def test_single_shard_fast_path_and_env_scrubbing(tmp_path: Path) -> None:
    repo, env = _init_synth_repo(tmp_path, "small-repo")
    (repo / "src").mkdir()
    (repo / "src/lib.rs").write_text("pub fn v() -> u32 {\n    1\n}\n", encoding="utf-8")
    _gac(repo, env, "seed")
    base_oid = _rev_parse(repo, env)

    (repo / "src/lib.rs").write_text(
        "pub fn v() -> u32 {\n    42\n}\n\npub struct Token {\n    pub id: u64,\n}\n",
        encoding="utf-8",
    )
    _gac(repo, env, "small change")
    target_oid = _rev_parse(repo, env)

    # Poison GIT_DIR in process environment to verify scrub_git_context_env() protects git calls.
    old_git_dir = os.environ.get("GIT_DIR")
    os.environ["GIT_DIR"] = str(tmp_path / "nonexistent-poison-git-dir")
    try:
        entries, inv_sha = ws.compute_range_inventory(str(repo), base_oid, target_oid)
        shards = ws.build_review_shards(str(repo), base_oid, target_oid)
    finally:
        if old_git_dir is None:
            os.environ.pop("GIT_DIR", None)
        else:
            os.environ["GIT_DIR"] = old_git_dir

    assert len(entries) == 1
    assert entries[0].path == "src/lib.rs"
    assert entries[0].status == "M"
    assert len(inv_sha) == 64

    assert len(shards) == 1
    only = shards[0]
    assert only.is_synthesis is False
    assert only.index == 1
    assert only.total == 1
    assert only.paths == ["src/lib.rs"]
    assert only.char_count == len(only.body) <= ws.MAX_SHARD_DIFF_CHARS
    assert only.est_tokens == ws.estimate_tokens(only.body) <= 63_000


def test_large_1_1m_single_hunk_and_3_8m_multicrate_repo(tmp_path: Path) -> None:
    repo, env = _init_synth_repo(tmp_path, "multicrate-38m")
    (repo / "Cargo.toml").write_text(
        '[workspace]\nmembers = ["crates/core", "crates/render", "crates/sim"]\n',
        encoding="utf-8",
    )
    for pkg in ("core", "render", "sim"):
        (repo / f"crates/{pkg}/src").mkdir(parents=True)
        (repo / f"crates/{pkg}/Cargo.toml").write_text(
            f'[package]\nname = "{pkg}"\nversion = "0.1.0"\nedition = "2024"\n',
            encoding="utf-8",
        )
        (repo / f"crates/{pkg}/src/lib.rs").write_text(
            f"pub fn init_{pkg}() -> usize {{ 0 }}\n",
            encoding="utf-8",
        )
    (repo / "shaders/bevy").mkdir(parents=True)
    (repo / "shaders/bevy/ashbreak.wesl").write_text(
        "import package::common::Grade;\n@group(0) @binding(0) var<uniform> u_time: f32;\n",
        encoding="utf-8",
    )
    _gac(repo, env, "base workspace")
    base_oid = _rev_parse(repo, env)

    # 1. Newly added 1.15M-char single-hunk .rs file.
    single_hunk_lines = [
        f"pub fn generated_kernel_{i:05d}(x: u64, y: u64) -> u64 {{ (x ^ y).wrapping_add({i}) }}\n"
        for i in range(14_500)
    ]
    huge_rs_text = "".join(single_hunk_lines)
    assert len(huge_rs_text) > 1_100_000
    (repo / "crates/render/src/monolith_generated.rs").write_text(huge_rs_text, encoding="utf-8")

    # 2. Additional source, test, Cargo.toml, and WESL diffs bringing total range > 3.8M chars.
    chunk_template = (
        "    let acc = state.step_tick(idx).wrapping_mul(0x9e37_79b9) ^ 0x517c_c1b7;\n"
    )
    body_220k = "pub struct SubSystemState { pub ticks: u64 }\n" + (chunk_template * 3_100)
    assert len(body_220k) > 220_000
    for pkg in ("core", "render", "sim"):
        (repo / f"crates/{pkg}/Cargo.toml").write_text(
            f'[package]\nname = "{pkg}"\nversion = "0.2.0"\nedition = "2024"\n'
            '[features]\nfast_loop = []\n',
            encoding="utf-8",
        )
        for mod_idx in range(4):
            mod_text = (
                f"pub enum Mode{mod_idx} {{ Fast, Full }}\n"
                f"pub trait Stage{mod_idx} {{ fn run(&self) -> u64; }}\n"
                f"pub type Handle{mod_idx} = u32;\n"
                f"pub const LIMIT_{mod_idx}: usize = {mod_idx + 10};\n"
                + body_220k
            )
            (repo / f"crates/{pkg}/src/stage_{mod_idx}.rs").write_text(mod_text, encoding="utf-8")

    (repo / "shaders/bevy/ashbreak.wesl").write_text(
        "import package::common::{Grade, Slab};\n"
        "@group(0) @binding(0) var<uniform> u_time: f32;\n"
        "@group(1) @binding(2) var slab_tex: texture_2d<f32>;\n"
        "@vertex\n"
        "fn vs_main(@location(0) pos: vec3<f32>) -> @builtin(position) vec4<f32> {\n"
        "    return vec4<f32>(pos, 1.0);\n"
        "}\n"
        "@fragment\n"
        "fn fs_main() -> @location(0) vec4<f32> {\n"
        "    return vec4<f32>(u_time, 0.0, 0.0, 1.0);\n"
        "}\n",
        encoding="utf-8",
    )
    _gac(repo, env, "3.8M multi-crate expansion")
    target_oid = _rev_parse(repo, env)

    entries, inv_sha = ws.compute_range_inventory(str(repo), base_oid, target_oid)
    ledger = ws.compact_verified_generated_files(
        str(repo), base_oid, target_oid, entries=entries, range_inventory_sha256=inv_sha
    )
    total_raw_chars = sum(len(p) for p in ledger.raw_patches_by_path.values())
    assert total_raw_chars >= 3_800_000

    shards = ws.build_review_shards(str(repo), base_oid, target_oid, ledger=ledger)
    assert len(shards) > 10

    content_shards = [s for s in shards if not s.is_synthesis]
    synth_shards = [s for s in shards if s.is_synthesis]
    assert len(content_shards) >= 15
    assert len(synth_shards) >= 1
    assert synth_shards[0].slug == "synth#1"

    for idx, shard in enumerate(shards, 1):
        assert shard.index == idx
        assert shard.total == len(shards)
        assert shard.char_count == len(shard.body)
        assert shard.est_tokens == ws.estimate_tokens(shard.body)
        assert shard.char_count <= ws.MAX_SHARD_DIFF_CHARS
        assert shard.est_tokens <= 63_000
        assert shard.shard_sha256 == hashlib.sha256(shard.body.encode("utf-8")).hexdigest()

    # Verify intra-hunk windowing markers and repeated diff/file/hunk headers on 1.1M-char file.
    monolith_shards = [
        s for s in content_shards if "crates/render/src/monolith_generated.rs" in s.paths
    ]
    assert len(monolith_shards) >= 5
    for m_shard in monolith_shards:
        assert "diff --git a/crates/render/src/monolith_generated.rs" in m_shard.body
        assert "+++ b/crates/render/src/monolith_generated.rs" in m_shard.body
        assert "@@ -0,0 +1,14500 @@" in m_shard.body
        assert "[window " in m_shard.body

    # Verify synthesis shard contents: --stat, ledger, pub Rust items, Cargo.toml, WESL contracts.
    combined_synth = "\n".join(s.body for s in synth_shards)
    assert "### Full Range Diff Stat" in combined_synth
    assert "### Transformation Ledger Summary" in combined_synth
    assert inv_sha in combined_synth
    assert "crates/core/Cargo.toml" in combined_synth
    assert "fast_loop" in combined_synth
    assert "pub enum Mode0" in combined_synth
    assert "pub trait Stage0" in combined_synth
    assert "pub type Handle0" in combined_synth
    assert "pub const LIMIT_0" in combined_synth
    assert "import package::common::{Grade, Slab};" in combined_synth
    assert "@group(1) @binding(2)" in combined_synth
    assert "@vertex" in combined_synth
    assert "@fragment" in combined_synth

    # Explicit lossless reconstruction check + negative tamper test.
    ws.verify_lossless_reconstruction(ledger, shards)
    tampered_body = "\n".join(
        ln
        for ln in monolith_shards[0].body.splitlines()
        if "generated_kernel_00010" not in ln
    ) + "\n"
    tampered_shard = ws.ReviewShard(
        slug=monolith_shards[0].slug,
        index=monolith_shards[0].index,
        total=monolith_shards[0].total,
        is_synthesis=False,
        paths=monolith_shards[0].paths,
        body=tampered_body,
        char_count=len(tampered_body),
        est_tokens=ws.estimate_tokens(tampered_body),
        shard_sha256="0" * 64,
        hunk_anchors=monolith_shards[0].hunk_anchors,
    )
    broken_list = [
        tampered_shard if s.index == monolith_shards[0].index else s for s in shards
    ]
    with pytest.raises(AssertionError, match="lossless verbatim reconstruction failed"):
        ws.verify_lossless_reconstruction(ledger, broken_list)


def test_token_dense_hex_fixture_splits_below_240k_char_cap(tmp_path: Path) -> None:
    repo, env = _init_synth_repo(tmp_path, "dense-hex")
    (repo / "src").mkdir()
    (repo / "src/lut.rs").write_text("pub const LUT: &[u8] = &[];\n", encoding="utf-8")
    _gac(repo, env, "seed")
    base_oid = _rev_parse(repo, env)

    # 180,000 chars of dense 0x1a,0x2b,... across 1,800 lines (100 chars/line).
    row = "0x1a,0x2b,0x3c,0x4d,0x5e,0x6f,0x7a,0x8b,0x9c,0xad," * 2  # 100 chars
    lines = ["pub const LUT: &[u8] = &[\n", *[f"    {row}\n" for _ in range(1_750)], "];\n"]
    dense_rs = "".join(lines)
    assert 175_000 <= len(dense_rs) <= 190_000
    (repo / "src/lut.rs").write_text(dense_rs, encoding="utf-8")
    _gac(repo, env, "dense hex table")
    target_oid = _rev_parse(repo, env)

    ledger = ws.compact_verified_generated_files(str(repo), base_oid, target_oid)
    raw_diff = ledger.raw_patches_by_path["src/lut.rs"]
    assert len(raw_diff) < ws.MAX_SHARD_DIFF_CHARS
    assert ws.estimate_tokens(raw_diff) > 63_000

    shards = ws.build_review_shards(str(repo), base_oid, target_oid, ledger=ledger)
    content_shards = [s for s in shards if not s.is_synthesis]
    synth_shards = [s for s in shards if s.is_synthesis]
    assert len(content_shards) >= 2
    assert len(synth_shards) == 1
    for shard in shards:
        assert shard.char_count <= ws.MAX_SHARD_DIFF_CHARS
        assert shard.est_tokens <= 63_000
    ws.verify_lossless_reconstruction(ledger, shards)


def test_single_200k_unbroken_line_splits_with_byte_slice_markers(tmp_path: Path) -> None:
    repo, env = _init_synth_repo(tmp_path, "unbroken-200k")
    (repo / "src").mkdir()
    (repo / "src/blob.rs").write_text("pub const RAW: &str = \"\";\n", encoding="utf-8")
    _gac(repo, env, "seed")
    base_oid = _rev_parse(repo, env)

    # Include multi-byte UTF-8 glyphs around the 120k split zone to test UTF-8 safe cutting.
    payload = ("A" * 119_740) + ("Ω" * 20) + ("B" * 80_240)
    unbroken_line = f'pub const RAW: &str = "{payload}";\n'
    assert len(unbroken_line) > 200_000
    (repo / "src/blob.rs").write_text(unbroken_line, encoding="utf-8")
    _gac(repo, env, "200k single line")
    target_oid = _rev_parse(repo, env)

    ledger = ws.compact_verified_generated_files(str(repo), base_oid, target_oid)
    shards = ws.build_review_shards(str(repo), base_oid, target_oid, ledger=ledger)
    content_shards = [s for s in shards if not s.is_synthesis]
    assert len(content_shards) >= 2
    joined_content = "\n".join(s.body for s in content_shards)
    assert "byte_slice 0.." in joined_content
    for shard in shards:
        assert shard.char_count <= ws.MAX_SHARD_DIFF_CHARS
        assert shard.est_tokens <= 63_000
        for ln in shard.body.splitlines():
            assert len(ln) <= ws.MAX_SINGLE_LINE_CHARS
    ws.verify_lossless_reconstruction(ledger, shards)


def test_src_and_matching_test_co_shard_together(tmp_path: Path) -> None:
    repo, env = _init_synth_repo(tmp_path, "coshard")
    (repo / "src").mkdir()
    (repo / "tests").mkdir()
    (repo / "src/alpha.rs").write_text("pub fn a() {}\n", encoding="utf-8")
    (repo / "src/drum48.rs").write_text("pub fn beat() {}\n", encoding="utf-8")
    (repo / "src/omega.rs").write_text("pub fn z() {}\n", encoding="utf-8")
    _gac(repo, env, "seed")
    base_oid = _rev_parse(repo, env)

    # Make alpha.rs (~105k chars / ~47k tokens) and omega.rs (~105k chars / ~47k tokens)
    # large enough to force multiple src#* shards while each single unit fits within 63k tokens.
    pad_105k = "".join(
        f"pub fn helper_{i:04d}(v: u32) -> u32 {{ v.wrapping_add({i}) }}\n" for i in range(1_800)
    )
    pad_30k = "".join(
        f"pub fn drum_step_{i:04d}(v: u32) -> u32 {{ v ^ {i} }}\n" for i in range(550)
    )
    (repo / "src/alpha.rs").write_text(pad_105k, encoding="utf-8")
    (repo / "src/omega.rs").write_text(pad_105k, encoding="utf-8")
    (repo / "src/drum48.rs").write_text(pad_30k, encoding="utf-8")
    (repo / "tests/r34_drum48_narrator_tests.rs").write_text(
        "#[test]\nfn drum48_narrator_contract() {\n    assert_eq!(2 + 2, 4);\n}\n" + pad_30k,
        encoding="utf-8",
    )
    # Also test import-based co-sharding when filename lacks stem.
    (repo / "tests/r34_misc_suite.rs").write_text(
        "use crate::omega::helper_0001;\n#[test]\nfn check_omega() {}\n",
        encoding="utf-8",
    )
    _gac(repo, env, "multi-file src and tests")
    target_oid = _rev_parse(repo, env)

    shards = ws.build_review_shards(str(repo), base_oid, target_oid)
    content_shards = [s for s in shards if not s.is_synthesis]
    assert len(content_shards) >= 3

    drum_shards = [s for s in content_shards if "src/drum48.rs" in s.paths]
    assert len(drum_shards) == 1
    assert "tests/r34_drum48_narrator_tests.rs" in drum_shards[0].paths

    omega_shards = [s for s in content_shards if "src/omega.rs" in s.paths]
    assert len(omega_shards) == 1
    assert "tests/r34_misc_suite.rs" in omega_shards[0].paths


def test_compaction_verified_manifests_and_cargo_lock_third_party_edges(tmp_path: Path) -> None:
    repo, env = _init_synth_repo(tmp_path, "compaction-ok")
    assets = repo / "assets"
    (assets / "glb").mkdir(parents=True)

    glb_a_v1 = _minimal_clean_glb(b"bell_v1")
    glb_b_v1 = _minimal_clean_glb(b"belt_v1")
    (assets / "glb/keystone.glb").write_bytes(glb_a_v1)
    (assets / "glb/belt.glb").write_bytes(glb_b_v1)

    sha_a1 = hashlib.sha256(glb_a_v1).hexdigest()
    sha_b1 = hashlib.sha256(glb_b_v1).hexdigest()

    (assets / "SHA256SUMS.pinned").write_text(
        f"{sha_a1}  glb/keystone.glb\n{sha_b1}  glb/belt.glb\n",
        encoding="utf-8",
    )
    (assets / "r34_monumental_glb_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "v05",
                "authored_policy": "strict-ortho-v1",
                "files": [
                    {
                        "path": "glb/keystone.glb",
                        "name": "Keystone_Bell",
                        "sha256": sha_a1,
                        "bytes": len(glb_a_v1),
                        "triangles": 7120,
                        "lod": 0,
                        "node_triangles": {"Bell": 7120},
                        "occupancy_sha256": "11" * 32,
                        "bounds": [0.0, 0.0, 0.0, 4.0, 8.0, 4.0],
                    },
                    {
                        "path": "glb/belt.glb",
                        "name": "Belt_Straight",
                        "sha256": sha_b1,
                        "bytes": len(glb_b_v1),
                        "triangles": 420,
                        "lod": 0,
                        "node_triangles": {"Belt": 420},
                        "occupancy_sha256": "22" * 32,
                        "bounds": [0.0, 0.0, 0.0, 1.0, 1.0, 1.0],
                    },
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (assets / "ARCHIVE_MANIFEST.json").write_text(
        json.dumps(
            {
                "total_files": 1,
                "total_bytes": len(glb_a_v1),
                "assets": [
                    {"path": "glb/keystone.glb", "sha256": sha_a1, "bytes": len(glb_a_v1)}
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (repo / "Cargo.lock").write_text(
        'version = 4\n\n'
        '[[package]]\nname = "skyblock-bevy"\nversion = "0.1.0"\n'
        'dependencies = [\n "wesl",\n]\n\n'
        '[[package]]\nname = "wesl"\nversion = "0.6.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        f'checksum = "{"aa" * 32}"\n'
        'dependencies = [\n "naga 30.0.1",\n]\n\n'
        '[[package]]\nname = "naga"\nversion = "30.0.1"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        f'checksum = "{"bb" * 32}"\n',
        encoding="utf-8",
    )
    _gac(repo, env, "seed manifests and lock")
    base_oid = _rev_parse(repo, env)

    # Update keystone.glb, remove belt.glb, add drum.glb, and modify third-party Cargo.lock edge!
    glb_a_v2 = _minimal_clean_glb(b"drum_v2_updated")
    glb_c_v1 = _minimal_clean_glb(b"citadel_v1")
    (assets / "glb/keystone.glb").write_bytes(glb_a_v2)
    (assets / "glb/belt.glb").unlink()
    (assets / "glb/citadel.glb").write_bytes(glb_c_v1)

    sha_a2 = hashlib.sha256(glb_a_v2).hexdigest()
    sha_c1 = hashlib.sha256(glb_c_v1).hexdigest()

    (assets / "SHA256SUMS.pinned").write_text(
        f"{sha_a2}  glb/keystone.glb\n{sha_c1}  glb/citadel.glb\n",
        encoding="utf-8",
    )
    (assets / "r34_monumental_glb_manifest.json").write_text(
        json.dumps(
            {
                "schema_version": "v05",
                "authored_policy": "strict-ortho-v2-cutaway",
                "files": [
                    {
                        "path": "glb/keystone.glb",
                        "name": "Keystone_Drum",
                        "sha256": sha_a2,
                        "bytes": len(glb_a_v2),
                        "triangles": 17490,
                        "lod": 0,
                        "node_triangles": {"Drum": 17490},
                        "occupancy_sha256": "33" * 32,
                        "bounds": [0.0, 0.0, 0.0, 6.0, 12.0, 6.0],
                        "cutaway_layer": "upper_shell",
                    },
                    {
                        "path": "glb/citadel.glb",
                        "name": "Citadel_Interlock",
                        "sha256": sha_c1,
                        "bytes": len(glb_c_v1),
                        "triangles": 9800,
                        "lod": 0,
                        "node_triangles": {"Citadel": 9800},
                        "occupancy_sha256": "44" * 32,
                        "bounds": [0.0, 0.0, 0.0, 8.0, 16.0, 8.0],
                    },
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (assets / "ARCHIVE_MANIFEST.json").write_text(
        json.dumps(
            {
                "total_files": 2,
                "total_bytes": len(glb_a_v2) + len(glb_c_v1),
                "assets": [
                    {"path": "glb/keystone.glb", "sha256": sha_a2, "bytes": len(glb_a_v2)},
                    {"path": "glb/citadel.glb", "sha256": sha_c1, "bytes": len(glb_c_v1)},
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    # Note: wesl stays at 0.6.0; ONLY its third-party dependency edges change!
    (repo / "Cargo.lock").write_text(
        'version = 4\n\n'
        '[[package]]\nname = "skyblock-bevy"\nversion = "0.1.0"\n'
        'dependencies = [\n "wesl",\n]\n\n'
        '[[package]]\nname = "wesl"\nversion = "0.6.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        f'checksum = "{"aa" * 32}"\n'
        'dependencies = [\n "naga 30.0.2",\n "spirv 0.3.0",\n]\n\n'
        '[[package]]\nname = "naga"\nversion = "30.0.2"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        f'checksum = "{"cc" * 32}"\n\n'
        '[[package]]\nname = "spirv"\nversion = "0.3.0"\n'
        'source = "registry+https://github.com/rust-lang/crates.io-index"\n'
        f'checksum = "{"dd" * 32}"\n',
        encoding="utf-8",
    )
    _gac(repo, env, "update manifests and third-party lock edges")
    target_oid = _rev_parse(repo, env)

    entries, inv_sha = ws.compute_range_inventory(str(repo), base_oid, target_oid)
    ledger = ws.compact_verified_generated_files(
        str(repo), base_oid, target_oid, entries=entries, range_inventory_sha256=inv_sha
    )
    assert ledger.manifest_verify_ok is True
    by_path = ledger.by_path()
    assert set(by_path.keys()) == {e.path for e in entries}

    # Check binary notices for GLBs.
    for glb_rel in ("assets/glb/keystone.glb", "assets/glb/belt.glb", "assets/glb/citadel.glb"):
        assert by_path[glb_rel].disposition == "binary_notice"

    # Check SHA256SUMS compaction.
    assert by_path["assets/SHA256SUMS.pinned"].disposition == "compacted_verified"
    sums_txt = ledger.rendered_by_path["assets/SHA256SUMS.pinned"]
    assert f"~ glb/keystone.glb  sha256={sha_a1[:16]} -> {sha_a2[:16]}" in sums_txt
    assert f"+ glb/citadel.glb  sha256={sha_c1[:16]}" in sums_txt
    assert f"- glb/belt.glb  sha256={sha_b1[:16]}" in sums_txt

    # Check *glb_manifest.json compaction + verbatim authored top-level and extra asset keys.
    assert by_path["assets/r34_monumental_glb_manifest.json"].disposition == "compacted_verified"
    glb_m_txt = ledger.rendered_by_path["assets/r34_monumental_glb_manifest.json"]
    assert "strict-ortho-v1" in glb_m_txt and "strict-ortho-v2-cutaway" in glb_m_txt
    assert "triangles: 7120 -> 17490" in glb_m_txt
    assert "Keystone_Bell" in glb_m_txt and "Keystone_Drum" in glb_m_txt
    assert "upper_shell" in glb_m_txt

    # Check ARCHIVE_MANIFEST.json compaction.
    assert by_path["assets/ARCHIVE_MANIFEST.json"].disposition == "compacted_verified"

    # Check Cargo.lock third-party dependency-edge preservation.
    assert by_path["Cargo.lock"].disposition == "compacted_verified"
    lock_txt = ledger.rendered_by_path["Cargo.lock"]
    assert "~ wesl (0.6.0)" in lock_txt
    assert "- dep: naga 30.0.1" in lock_txt
    assert "+ dep: naga 30.0.2" in lock_txt
    assert "+ dep: spirv 0.3.0" in lock_txt
    assert "+ spirv@0.3.0" in lock_txt
    assert "~ naga (30.0.1 -> 30.0.2)" in lock_txt

    shards = ws.build_review_shards(str(repo), base_oid, target_oid, ledger=ledger)
    ws.verify_lossless_reconstruction(ledger, shards)


def test_fail_closed_fallbacks_on_tampered_dup_key_exec_and_bad_toml(tmp_path: Path) -> None:
    # 1. Tampered SHA256SUMS.pinned -> wbverify fails -> falls back to verbatim raw diff.
    repo1, env1 = _init_synth_repo(tmp_path, "tampered-sums")
    (repo1 / "assets").mkdir()
    blob = _minimal_clean_glb(b"ok")
    (repo1 / "assets/mesh.glb").write_bytes(blob)
    good_sha = hashlib.sha256(blob).hexdigest()
    (repo1 / "assets/SHA256SUMS.pinned").write_text(
        f"{good_sha}  mesh.glb\n", encoding="utf-8"
    )
    _gac(repo1, env1, "good seed")
    b1 = _rev_parse(repo1, env1)

    wrong_sha = "f" * 64
    (repo1 / "assets/SHA256SUMS.pinned").write_text(
        f"{wrong_sha}  mesh.glb\n", encoding="utf-8"
    )
    _gac(repo1, env1, "tampered hash")
    t1 = _rev_parse(repo1, env1)

    led1 = ws.compact_verified_generated_files(str(repo1), b1, t1)
    assert led1.manifest_verify_ok is False
    e_sums = led1.by_path()["assets/SHA256SUMS.pinned"]
    assert e_sums.disposition == "verbatim"
    assert f"+{wrong_sha}  mesh.glb" in led1.rendered_by_path["assets/SHA256SUMS.pinned"]

    # 2. Duplicate-key *glb_manifest.json -> strict JSON parser & wbverify refuse -> verbatim.
    repo2, env2 = _init_synth_repo(tmp_path, "dup-json")
    (repo2 / "assets").mkdir()
    (repo2 / "assets/mesh.glb").write_bytes(blob)
    (repo2 / "assets/r34_glb_manifest.json").write_text(
        json.dumps({"files": [{"path": "mesh.glb", "sha256": good_sha}]}) + "\n",
        encoding="utf-8",
    )
    _gac(repo2, env2, "seed json")
    b2 = _rev_parse(repo2, env2)

    dup_json_raw = (
        '{\n'
        f'  "files": [{{"path": "missing.glb", "sha256": "{"0" * 64}"}}],\n'
        f'  "files": [{{"path": "mesh.glb", "sha256": "{good_sha}"}}]\n'
        '}\n'
    )
    (repo2 / "assets/r34_glb_manifest.json").write_text(dup_json_raw, encoding="utf-8")
    _gac(repo2, env2, "dup key json")
    t2 = _rev_parse(repo2, env2)

    led2 = ws.compact_verified_generated_files(str(repo2), b2, t2)
    e_dup = led2.by_path()["assets/r34_glb_manifest.json"]
    assert e_dup.disposition == "verbatim"
    assert "missing.glb" in led2.rendered_by_path["assets/r34_glb_manifest.json"]

    # 3. Executable 100755 manifest and unknown-table Cargo.lock -> refuse compaction -> verbatim.
    repo3, env3 = _init_synth_repo(tmp_path, "exec-manifest")
    (repo3 / "assets").mkdir()
    (repo3 / "assets/mesh.glb").write_bytes(blob)
    sums3 = repo3 / "assets/SHA256SUMS.pinned"
    sums3.write_text(f"{good_sha}  mesh.glb\n", encoding="utf-8")
    (repo3 / "Cargo.lock").write_text("version = 4\n", encoding="utf-8")
    _gac(repo3, env3, "seed regular")
    b3 = _rev_parse(repo3, env3)

    sums3.write_text(f"# valid comment\n{good_sha}  mesh.glb\n", encoding="utf-8")
    sums3.chmod(0o755)
    (repo3 / "Cargo.lock").write_text(
        'version = 4\n\n[unexpected_custom_table]\nsecret_hook = "run"\n',
        encoding="utf-8",
    )
    _gac(repo3, env3, "chmod +x manifest and extra Cargo.lock table")
    t3 = _rev_parse(repo3, env3)

    led3 = ws.compact_verified_generated_files(str(repo3), b3, t3)
    # Note: wbverify passes on 100755 SHA256SUMS, so ONLY our strict 100644 mode guard catches it!
    assert led3.manifest_verify_ok is True
    e_exec = led3.by_path()["assets/SHA256SUMS.pinned"]
    assert e_exec.mode_new == "100755"
    assert e_exec.disposition == "verbatim"
    assert "100755" in (e_exec.fallback_reason or "")

    e_lock = led3.by_path()["Cargo.lock"]
    assert e_lock.disposition == "verbatim"
    assert "+[unexpected_custom_table]" in led3.rendered_by_path["Cargo.lock"]

    shards3 = ws.build_review_shards(str(repo3), b3, t3, ledger=led3)
    ws.verify_lossless_reconstruction(led3, shards3)


def test_empty_base_spaces_in_paths_multi_hunk_split_and_py_cosharding(tmp_path: Path) -> None:
    repo, env = _init_synth_repo(tmp_path, "edge-cases")
    (repo / "lib").mkdir()
    (repo / "tests").mkdir()
    (repo / "assets/glb").mkdir(parents=True)

    # Multi-hunk file with 4000 unchanged lines separating distant hunks.
    base_lines = [f"def base_line_{i:04d}():\n    return {i}\n" for i in range(2_500)]
    (repo / "lib/sharder_engine.py").write_text("".join(base_lines), encoding="utf-8")
    (repo / "assets/glb/step ramp v2.glb").write_bytes(_minimal_clean_glb(b"ramp1"))
    _gac(repo, env, "seed")
    base_oid = _rev_parse(repo, env)

    # Root-range EMPTY..base_oid inventory & sharding check.
    root_plan = ws.plan_review_shards(str(repo), "EMPTY", base_oid)
    assert len(root_plan.range_inventory) == 2
    assert root_plan.ledger.by_path()["assets/glb/step ramp v2.glb"].disposition == "binary_notice"
    ws.verify_lossless_reconstruction(root_plan.ledger, root_plan.shards)

    # Create two distant hunks (~75k chars each -> >63k tokens combined, <63k each) in lib/
    # plus matching Python test file tests/test_sharder_engine.py.
    mod_lines = list(base_lines)
    hunk_a = "".join(
        f"def added_top_{i:04d}(x: int) -> int:\n    return (x + {i}) ^ 0x1234\n"
        for i in range(1_250)
    )
    hunk_b = "".join(
        f"def added_bot_{i:04d}(x: int) -> int:\n    return (x * {i}) ^ 0x5678\n"
        for i in range(1_250)
    )
    mod_lines[10] = hunk_a
    mod_lines[2_480] = hunk_b
    (repo / "lib/sharder_engine.py").write_text("".join(mod_lines), encoding="utf-8")
    (repo / "tests/test_sharder_engine.py").write_text(
        "def test_engine_smoke():\n    assert True\n",
        encoding="utf-8",
    )
    (repo / "assets/glb/step ramp v2.glb").write_bytes(_minimal_clean_glb(b"ramp2"))
    _gac(repo, env, "distant hunks and space path")
    target_oid = _rev_parse(repo, env)

    plan = ws.plan_review_shards(str(repo), base_oid, target_oid)
    content_shards = [s for s in plan.shards if not s.is_synthesis]
    lib_shards = [s for s in content_shards if "lib/sharder_engine.py" in s.paths]
    # Distant hunks split cleanly at @@ hunk boundary across 2 lib#* shards without windowing!
    assert len(lib_shards) == 2
    assert any("tests/test_sharder_engine.py" in s.paths for s in lib_shards)
    for s in plan.shards:
        assert s.char_count <= ws.MAX_SHARD_DIFF_CHARS
        assert s.est_tokens <= 63_000
    assert plan.ledger.to_dict()["counts"]["binary_notice"] == 1
    ws.verify_lossless_reconstruction(plan.ledger, plan.shards)


def test_regular_file_and_symlink_type_conversions_both_directions(tmp_path: Path) -> None:
    repo, env = _init_synth_repo(tmp_path, "symlink-typechange")
    (repo / "lib").mkdir()
    target_p = repo / "lib/entry.py"
    target_p.write_text("VALUE = 1\n", encoding="utf-8")
    _gac(repo, env, "regular file seed")
    c_reg = _rev_parse(repo, env)

    target_p.unlink()
    target_p.symlink_to("real_entry.py")
    _gac(repo, env, "replace regular file with symlink")
    c_sym = _rev_parse(repo, env)

    plan_to_sym = ws.plan_review_shards(str(repo), c_reg, c_sym)
    assert len(plan_to_sym.range_inventory) == 1
    assert "deleted file mode" in plan_to_sym.ledger.raw_patches_by_path["lib/entry.py"]
    assert "new file mode 120000" in plan_to_sym.ledger.raw_patches_by_path["lib/entry.py"]
    ws.verify_lossless_reconstruction(plan_to_sym.ledger, plan_to_sym.shards)

    target_p.unlink()
    target_p.write_text("VALUE = 2\n", encoding="utf-8")
    _gac(repo, env, "replace symlink with regular file")
    c_reg2 = _rev_parse(repo, env)

    plan_to_reg = ws.plan_review_shards(str(repo), c_sym, c_reg2)
    assert len(plan_to_reg.range_inventory) == 1
    assert "deleted file mode 120000" in plan_to_reg.ledger.raw_patches_by_path["lib/entry.py"]
    assert "new file mode 100644" in plan_to_reg.ledger.raw_patches_by_path["lib/entry.py"]
    ws.verify_lossless_reconstruction(plan_to_reg.ledger, plan_to_reg.shards)
    cnt, fast_digest = ws.compute_range_inventory_digest(str(repo), c_sym, c_reg2)
    assert cnt == 1 and fast_digest == plan_to_reg.range_inventory_sha256


