"""Integration and performance tests for wb-wesl-check (Slice W1.3a)."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

import pytest
from _wb_test_helpers import REPO, _REAL_HOME, _env, _load_script, _stub

WESL_BIN = REPO / "bin" / "wb-wesl-check"


def _cargo_build_env(base_home: Path, state_dir: Path) -> Dict[str, str]:
    """Construct an isolated HOME/WB_STATE env that retains offline rustup/cargo caches."""
    env = _env(base_home, {"WB_STATE": str(state_dir), "WB_OFFLINE_ONLY": "1"})
    real_cargo = _REAL_HOME / ".cargo"
    real_rustup = _REAL_HOME / ".rustup"
    real_sccache = _REAL_HOME / ".cache" / "sccache"
    if real_cargo.is_dir():
        env["CARGO_HOME"] = str(real_cargo)
    if real_rustup.is_dir():
        env["RUSTUP_HOME"] = str(real_rustup)
    if real_sccache.is_dir():
        env["SCCACHE_DIR"] = str(real_sccache)
    path_parts = [str(real_cargo / "bin"), str(_REAL_HOME / ".local" / "bin"), env["PATH"]]
    env["PATH"] = os.pathsep.join(path_parts)
    return env


@pytest.fixture(scope="module")
def prebuilt_validator_bin_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Compile (or reuse exact source-hash-matched) standalone Rust validator binary offline."""
    build_home = tmp_path_factory.mktemp("wesl-build-home")
    build_state = build_home / "state"
    wesl_mod = _load_script("wb_wesl_check_mod", WESL_BIN)
    src_hash = wesl_mod.validator_source_hash()
    expected_name = f"wb-wesl-check-{src_hash[:12]}"
    host_cached = (
        _REAL_HOME
        / ".local"
        / "share"
        / "factorio-workbench"
        / "state"
        / "tools"
        / "wb-wesl-check"
        / "bin"
        / expected_name
    )
    if os.environ.get("WB_FORCE_FRESH_WESL_BUILD") != "1" and host_cached.is_file():
        dst_dir = build_state / "tools" / "wb-wesl-check" / "bin"
        dst_dir.mkdir(parents=True, exist_ok=True)
        dst = dst_dir / expected_name
        shutil.copy2(host_cached, dst)
        dst.chmod(0o755)
    env = _cargo_build_env(build_home, build_state)
    res = subprocess.run(
        [sys.executable, str(WESL_BIN), "--prewarm", "--json"],
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert res.returncode == 0, f"--prewarm failed:\nstdout={res.stdout}\nstderr={res.stderr}"
    payload = json.loads(res.stdout)
    assert payload["ok"] is True and payload["prewarmed"] is True
    bin_dir = build_state / "tools" / "wb-wesl-check" / "bin"
    bins = [p for p in bin_dir.iterdir() if p.is_file() and not p.name.endswith(".json")]
    assert len(bins) == 1, f"expected 1 cached validator binary, got {bins}"
    return bin_dir


def _seed_prebuilt_validator(state_dir: Path, prebuilt_bin_dir: Path) -> None:
    dst_dir = state_dir / "tools" / "wb-wesl-check" / "bin"
    dst_dir.mkdir(parents=True, exist_ok=True)
    for item in prebuilt_bin_dir.iterdir():
        if item.is_file() and not item.name.endswith(".json"):
            dst = dst_dir / item.name
            shutil.copy2(item, dst)
            dst.chmod(0o755)


def _write_fake_cargo_metadata(
    bin_dir: Path,
    *,
    packages: List[dict],
    workspace_members: Optional[List[str]] = None,
) -> Path:
    bin_dir.mkdir(parents=True, exist_ok=True)
    meta_json = json.dumps(
        {
            "packages": packages,
            "workspace_members": workspace_members or [],
            "version": 1,
        }
    )
    cargo_stub = bin_dir / "cargo"
    _stub(
        cargo_stub,
        "#!/usr/bin/env python3\n"
        "import sys\n"
        "if 'metadata' in sys.argv:\n"
        f"    sys.stdout.write({meta_json!r} + '\\n')\n"
        "    sys.exit(0)\n"
        "sys.stderr.write('unexpected cargo invocation: ' + ' '.join(sys.argv) + '\\n')\n"
        "sys.exit(99)\n",
    )
    return cargo_stub


def _setup_sample_wesl_project(tmp_path: Path) -> tuple[Path, Path]:
    """Create a multi-file WESL repo + simulated locked upstream Bevy packages."""
    upstream_root = tmp_path / "upstream-crates"
    bevy_pbr_src = upstream_root / "bevy_pbr-0.20.1" / "src" / "render"
    bevy_render_src = upstream_root / "bevy_render-0.20.1" / "src"
    custom_wgsl_src = upstream_root / "bevy_core_pipeline-0.20.1" / "src"
    bevy_pbr_src.mkdir(parents=True)
    bevy_render_src.mkdir(parents=True)
    custom_wgsl_src.mkdir(parents=True)

    for stub_pkg, stub_ver in (("wesl", "0.6.0"), ("naga", "30.0.2"), ("bevy_shader", "0.20.1")):
        pdir = upstream_root / f"{stub_pkg}-{stub_ver}"
        (pdir / "src").mkdir(parents=True)
        (pdir / "Cargo.toml").write_text(
            f'[package]\nname = "{stub_pkg}"\nversion = "{stub_ver}"\n',
            encoding="utf-8",
        )

    (upstream_root / "bevy_pbr-0.20.1" / "Cargo.toml").write_text(
        '[package]\nname = "bevy_pbr"\nversion = "0.20.1"\n', encoding="utf-8"
    )
    (upstream_root / "bevy_render-0.20.1" / "Cargo.toml").write_text(
        '[package]\nname = "bevy_render"\nversion = "0.20.1"\n', encoding="utf-8"
    )
    (upstream_root / "bevy_core_pipeline-0.20.1" / "Cargo.toml").write_text(
        '[package]\nname = "bevy_core_pipeline"\nversion = "0.20.1"\n', encoding="utf-8"
    )

    (bevy_render_src / "maths.wesl").write_text(
        "fn double_val(x: f32) -> f32 {\n    return x * 2.0;\n}\n",
        encoding="utf-8",
    )
    (bevy_pbr_src / "lighting.wesl").write_text(
        "import bevy_render::maths::double_val;\n"
        "fn brighten(c: vec3<f32>, boost: f32) -> vec3<f32> {\n"
        "    return c + vec3<f32>(double_val(boost) * 0.05);\n"
        "}\n",
        encoding="utf-8",
    )
    (custom_wgsl_src / "legacy_tonemap.wgsl").write_text(
        "#define_import_path bevy_core_pipeline::tonemap_custom\n"
        "fn clamp_hdr(c: vec3<f32>) -> vec3<f32> {\n"
        "    return clamp(c, vec3<f32>(0.0), vec3<f32>(16.0));\n"
        "}\n",
        encoding="utf-8",
    )

    repo = tmp_path / "game-repo"
    shaders = repo / "shaders" / "bevy"
    (repo / "src").mkdir(parents=True)
    shaders.mkdir(parents=True)
    (repo / "Cargo.toml").write_text(
        '[package]\nname = "sky-demo"\nversion = "0.1.0"\nedition = "2024"\n',
        encoding="utf-8",
    )
    (repo / "Cargo.lock").write_text("# locked\n", encoding="utf-8")
    (repo / "src" / "lib.rs").write_text("pub fn demo() {}\n", encoding="utf-8")

    # Shared library module (zero @vertex/@fragment/@compute attributes)
    (shaders / "ashbreak_grade_slab.wesl").write_text(
        "// Shared AshBreak grading library\n"
        "struct GradeParams {\n"
        "    exposure: f32,\n"
        "    warmth: f32,\n"
        "};\n\n"
        "fn compute_exposure_gain(p: GradeParams) -> f32 {\n"
        "    return p.exposure * (1.0 + p.warmth * 0.1);\n"
        "}\n",
        encoding="utf-8",
    )

    # Consumer shader using shared library, upstream Bevy WESL + #define_import_path WGSL,
    # Bevy constants::MATERIAL_BIND_GROUP, and @if(...) bool + int specialization matrix
    (shaders / "mat1_trimsheet_ext.wesl").write_text(
        "import bevy_pbr::render::lighting::brighten;\n"
        "import bevy_core_pipeline::tonemap_custom::clamp_hdr;\n"
        "import cinderloom::ashbreak_grade_slab::{GradeParams, compute_exposure_gain};\n\n"
        "@group(constants::MATERIAL_BIND_GROUP) @binding(0) var<uniform> grade: GradeParams;\n\n"
        "struct VsOut {\n"
        "    @builtin(position) position: vec4<f32>,\n"
        "    @location(0) color: vec3<f32>,\n"
        "};\n\n"
        "@vertex\n"
        "fn vertex(@builtin(vertex_index) vid: u32) -> VsOut {\n"
        "    var out: VsOut;\n"
        "    let x = f32(vid & 1u) * 2.0 - 1.0;\n"
        "    let y = f32((vid >> 1u) & 1u) * 2.0 - 1.0;\n"
        "    out.position = vec4<f32>(x, y, 0.0, 1.0);\n"
        "    let gain: f32 = compute_exposure_gain(grade);\n"
        "    out.color = vec3<f32>(gain);\n"
        "    return out;\n"
        "}\n\n"
        "@fragment\n"
        "fn fragment(in: VsOut) -> @location(0) vec4<f32> {\n"
        "    var rgb = in.color;\n"
        "    @if(HIGH_QUALITY_GRADE) {\n"
        "        rgb = brighten(rgb, f32(constants::GRADE_STEPS));\n"
        "    }\n"
        "    @if(MAY_DISCARD) {\n"
        "        if rgb.x < 0.001 {\n"
        "            discard;\n"
        "        }\n"
        "    }\n"
        "    return vec4<f32>(clamp_hdr(rgb), 1.0);\n"
        "}\n",
        encoding="utf-8",
    )

    (repo / ".wb.toml").write_text(
        '[wesl]\n'
        'shader_dir = "shaders/bevy"\n'
        'package_name = "cinderloom"\n\n'
        '[wesl.entry_points]\n'
        '"mat1_trimsheet_ext.wesl" = ["vertex", "fragment"]\n\n'
        '[wesl.specializations]\n'
        '"mat1_trimsheet_ext.wesl" = [\n'
        '    { HIGH_QUALITY_GRADE = false, MAY_DISCARD = false },\n'
        '    { HIGH_QUALITY_GRADE = true, GRADE_STEPS = 4, MAY_DISCARD = true },\n'
        ']\n',
        encoding="utf-8",
    )

    return repo, upstream_root


def _default_metadata_packages(repo: Path, upstream_root: Path) -> List[dict]:
    ws_id = "path+file://sky-demo#0.1.0"
    return [
        {
            "id": ws_id,
            "name": "sky-demo",
            "version": "0.1.0",
            "manifest_path": str(repo / "Cargo.toml"),
            "targets": [{"kind": ["lib"], "name": "sky_demo"}],
        },
        {
            "id": "registry+wesl#0.6.0",
            "name": "wesl",
            "version": "0.6.0",
            "manifest_path": str(upstream_root / "wesl-0.6.0" / "Cargo.toml"),
            "targets": [{"kind": ["lib"], "name": "wesl"}],
        },
        {
            "id": "registry+naga#30.0.2",
            "name": "naga",
            "version": "30.0.2",
            "manifest_path": str(upstream_root / "naga-30.0.2" / "Cargo.toml"),
            "targets": [{"kind": ["lib"], "name": "naga"}],
        },
        {
            "id": "registry+bevy_shader#0.20.1",
            "name": "bevy_shader",
            "version": "0.20.1",
            "manifest_path": str(upstream_root / "bevy_shader-0.20.1" / "Cargo.toml"),
            "targets": [{"kind": ["lib"], "name": "bevy_shader"}],
        },
        {
            "id": "registry+bevy_render#0.20.1",
            "name": "bevy_render",
            "version": "0.20.1",
            "manifest_path": str(upstream_root / "bevy_render-0.20.1" / "Cargo.toml"),
            "targets": [{"kind": ["lib"], "name": "bevy_render"}],
        },
        {
            "id": "registry+bevy_pbr#0.20.1",
            "name": "bevy_pbr",
            "version": "0.20.1",
            "manifest_path": str(upstream_root / "bevy_pbr-0.20.1" / "Cargo.toml"),
            "targets": [{"kind": ["lib"], "name": "bevy_pbr"}],
        },
        {
            "id": "registry+bevy_core_pipeline#0.20.1",
            "name": "bevy_core_pipeline",
            "version": "0.20.1",
            "manifest_path": str(upstream_root / "bevy_core_pipeline-0.20.1" / "Cargo.toml"),
            "targets": [{"kind": ["lib"], "name": "bevy_core_pipeline"}],
        },
    ]


def test_valid_multifile_project_cold_and_warm_timings_and_library_invalidation(
    tmp_path: Path, prebuilt_validator_bin_dir: Path
) -> None:
    state_dir = tmp_path / "state"
    _seed_prebuilt_validator(state_dir, prebuilt_validator_bin_dir)
    repo, upstream_root = _setup_sample_wesl_project(tmp_path)

    fake_bin = tmp_path / "fake-cargo-bin"
    _write_fake_cargo_metadata(
        fake_bin,
        packages=_default_metadata_packages(repo, upstream_root),
        workspace_members=["path+file://sky-demo#0.1.0"],
    )
    env = _env(tmp_path, {"WB_STATE": str(state_dir)})
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

    relaxed = os.environ.get("WB_CI_RELAXED_PERF") == "1"
    cold_budget_s = 3.0 if relaxed else 1.0
    warm_budget_s = 0.50 if relaxed else 0.15

    # 1. Cold validation (< 1.0s with pre-built validator binary)
    t_cold0 = time.perf_counter()
    r_cold = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    cold_wall_s = time.perf_counter() - t_cold0
    assert r_cold.returncode == 0, r_cold.stdout + r_cold.stderr
    cold_doc = json.loads(r_cold.stdout)
    assert cold_doc["ok"] is True
    assert cold_doc["cached"] is False
    assert cold_doc["validated_shaders"] == 1
    assert cold_doc["library_shaders"] == 1
    assert cold_doc["validated_variants"] == 2
    assert cold_doc["upstream_modules"] == 3
    assert cold_wall_s < cold_budget_s, f"cold WESL check took {cold_wall_s:.3f}s >= {cold_budget_s}s"

    # Receipt written in $WB_STATE/wesl-cache/<cache_key>.json with zero private paths
    receipt_file = state_dir / "wesl-cache" / f"{cold_doc['cache_key']}.json"
    assert receipt_file.is_file()

    # 2. Warm cached validation (< 150 ms)
    t_warm0 = time.perf_counter()
    r_warm = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    warm_wall_s = time.perf_counter() - t_warm0
    assert r_warm.returncode == 0, r_warm.stdout + r_warm.stderr
    warm_doc = json.loads(r_warm.stdout)
    assert warm_doc["ok"] is True
    assert warm_doc["cached"] is True
    assert warm_doc["cache_key"] == cold_doc["cache_key"]
    assert warm_wall_s < warm_budget_s, f"warm cached WESL check took {warm_wall_s:.3f}s >= {warm_budget_s}s"

    # 3. Edit shared library to return vec3<f32> instead of f32 -> invalidates cache &
    # catches consumer type mismatch with exact consumer file + line diagnostic!
    lib_path = repo / "shaders" / "bevy" / "ashbreak_grade_slab.wesl"
    orig_lib = lib_path.read_text(encoding="utf-8")
    lib_path.write_text(
        orig_lib.replace(
            "fn compute_exposure_gain(p: GradeParams) -> f32 {\n    return p.exposure * (1.0 + p.warmth * 0.1);\n}",
            "fn compute_exposure_gain(p: GradeParams) -> vec3<f32> {\n    return vec3<f32>(p.exposure);\n}",
        ),
        encoding="utf-8",
    )

    # Consumer line `let gain: f32 = compute_exposure_gain(grade);` is on line 18 of mat1_trimsheet_ext.wesl
    consumer_lines = (
        (repo / "shaders" / "bevy" / "mat1_trimsheet_ext.wesl").read_text(encoding="utf-8").splitlines()
    )
    expected_err_line = next(
        idx + 1 for idx, ln in enumerate(consumer_lines) if "let gain: f32 = compute_exposure_gain" in ln
    )

    r_mismatch = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_mismatch.returncode == 1, r_mismatch.stdout + r_mismatch.stderr
    mm_doc = json.loads(r_mismatch.stdout)
    assert mm_doc["ok"] is False
    assert mm_doc["error"] == "validation_failed"
    diags = mm_doc["diagnostics"]
    assert len(diags) >= 1
    assert diags[0]["file"] == "shaders/bevy/mat1_trimsheet_ext.wesl"
    assert diags[0]["line"] == expected_err_line
    assert f"shaders/bevy/mat1_trimsheet_ext.wesl:{expected_err_line}:" in diags[0]["message"]

    # Passing `--paths shaders/bevy/ashbreak_grade_slab.wesl` (library module!) automatically
    # re-validates reverse-dependent consumer `mat1_trimsheet_ext.wesl` and catches the mismatch!
    r_lib_paths = subprocess.run(
        [
            sys.executable,
            str(WESL_BIN),
            "--repo",
            str(repo),
            "--paths",
            "shaders/bevy/ashbreak_grade_slab.wesl",
        ],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_lib_paths.returncode == 1
    assert f"shaders/bevy/mat1_trimsheet_ext.wesl:{expected_err_line}:" in r_lib_paths.stderr

    # Restore shared library -> passes again cleanly
    lib_path.write_text(orig_lib, encoding="utf-8")
    r_restored = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--no-cache", "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_restored.returncode == 0
    assert json.loads(r_restored.stdout)["cached"] is False


def test_broken_import_missing_entry_point_and_naga_oil_ifdef(
    tmp_path: Path, prebuilt_validator_bin_dir: Path
) -> None:
    state_dir = tmp_path / "state"
    _seed_prebuilt_validator(state_dir, prebuilt_validator_bin_dir)
    repo, upstream_root = _setup_sample_wesl_project(tmp_path)

    fake_bin = tmp_path / "fake-cargo-bin"
    _write_fake_cargo_metadata(
        fake_bin,
        packages=_default_metadata_packages(repo, upstream_root),
        workspace_members=["path+file://sky-demo#0.1.0"],
    )
    env = _env(tmp_path, {"WB_STATE": str(state_dir)})
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

    mat_path = repo / "shaders" / "bevy" / "mat1_trimsheet_ext.wesl"
    orig_mat = mat_path.read_text(encoding="utf-8")

    # 1. Broken import fails closed (exit 1) — both missing module and missing symbol
    mat_path.write_text("import bevy_pbr::render::does_not_exist::foo;\n" + orig_mat, encoding="utf-8")
    r_imp = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_imp.returncode == 1
    imp_doc = json.loads(r_imp.stdout)
    assert imp_doc["ok"] is False
    assert any("does_not_exist" in d["message"] for d in imp_doc.get("diagnostics", []))

    mat_path.write_text("import bevy_render::maths::no_such_symbol;\n" + orig_mat, encoding="utf-8")
    r_sym = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_sym.returncode == 1
    sym_doc = json.loads(r_sym.stdout)
    assert sym_doc["ok"] is False
    assert any("no_such_symbol" in d["message"] for d in sym_doc.get("diagnostics", []))

    # 2. Missing expected @fragment entry point fails closed (exit 1)
    mat_path.write_text(
        "@vertex\nfn vertex(@builtin(vertex_index) vid: u32) -> @builtin(position) vec4<f32> {\n"
        "    return vec4<f32>(f32(vid), 0.0, 0.0, 1.0);\n}\n",
        encoding="utf-8",
    )
    r_ep = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_ep.returncode == 1
    ep_doc = json.loads(r_ep.stdout)
    assert ep_doc["ok"] is False
    assert any(
        d["kind"] == "missing_entry_point" and "`fragment`" in d["message"]
        for d in ep_doc.get("diagnostics", [])
    )

    # 3. Untranslated naga_oil `#ifdef` preprocessor directive fails closed with clear diagnostic
    mat_path.write_text(
        "#ifdef LEGACY_NAGA_OIL_FLAG\n" + orig_mat + "\n#endif\n",
        encoding="utf-8",
    )
    r_ifdef = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_ifdef.returncode == 1
    ifdef_doc = json.loads(r_ifdef.stdout)
    assert ifdef_doc["ok"] is False
    assert ifdef_doc["diagnostics"][0]["kind"] == "untranslated_naga_oil_directive"
    assert ifdef_doc["diagnostics"][0]["line"] == 1


def test_fail_closed_exit_codes_no_config_missing_sources_and_version_drift(
    tmp_path: Path, prebuilt_validator_bin_dir: Path
) -> None:
    state_dir = tmp_path / "state"
    _seed_prebuilt_validator(state_dir, prebuilt_validator_bin_dir)
    env = _env(tmp_path, {"WB_STATE": str(state_dir)})

    # 1. Missing [wesl] and no .wesl files -> exit 2 (`no_wesl_config`)
    empty_repo = tmp_path / "empty-repo"
    empty_repo.mkdir()
    r_nocfg = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(empty_repo), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_nocfg.returncode == 2
    assert json.loads(r_nocfg.stdout)["error"] == "no_wesl_config"

    # [wesl] present in .wb.toml, but 0 .wesl files under shader_dir -> exit 2 (`no_wesl_config`)
    (empty_repo / ".wb.toml").write_text('[wesl]\nshader_dir = "shaders/bevy"\n', encoding="utf-8")
    r_nofiles = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(empty_repo), "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_nofiles.returncode == 2
    assert json.loads(r_nofiles.stdout)["error"] == "no_wesl_config"

    # 2. Missing offline upstream Bevy shader directory -> exit 1 (`missing_offline_shader_sources`)
    repo, upstream_root = _setup_sample_wesl_project(tmp_path)
    fake_bin = tmp_path / "fake-cargo-bin"
    pkgs_missing_dir = _default_metadata_packages(repo, upstream_root)
    for p in pkgs_missing_dir:
        if p["name"] == "bevy_pbr":
            p["manifest_path"] = str(tmp_path / "nonexistent-bevy-pbr-0.20.1" / "Cargo.toml")
    _write_fake_cargo_metadata(
        fake_bin,
        packages=pkgs_missing_dir,
        workspace_members=["path+file://sky-demo#0.1.0"],
    )
    env_cargo = dict(env, PATH=f"{fake_bin}{os.pathsep}{env['PATH']}")
    r_miss = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--json"],
        env=env_cargo,
        capture_output=True,
        text=True,
    )
    assert r_miss.returncode == 1
    miss_doc = json.loads(r_miss.stdout)
    assert miss_doc["ok"] is False
    assert miss_doc["error"] == "missing_offline_shader_sources"
    assert miss_doc["package"] == "bevy_pbr"

    # 3. Version drift on `wesl` (`0.7.0` vs `0.6.0`) and `naga` (`29.0.0` vs `30.0.2`) -> exit 1 (`validator_version_drift`)
    for drifted_crate, drifted_ver in (("wesl", "0.7.0"), ("naga", "29.0.0"), ("bevy_shader", "0.19.0")):
        pkgs_drift = _default_metadata_packages(repo, upstream_root)
        for p in pkgs_drift:
            if p["name"] == drifted_crate:
                p["version"] = drifted_ver
        _write_fake_cargo_metadata(
            fake_bin,
            packages=pkgs_drift,
            workspace_members=["path+file://sky-demo#0.1.0"],
        )
        r_drift = subprocess.run(
            [sys.executable, str(WESL_BIN), "--repo", str(repo), "--no-cache", "--json"],
            env=env_cargo,
            capture_output=True,
            text=True,
        )
        assert r_drift.returncode == 1, f"expected drift exit 1 for {drifted_crate}={drifted_ver}"
        drift_doc = json.loads(r_drift.stdout)
        assert drift_doc["ok"] is False
        assert drift_doc["error"] == "validator_version_drift"
        assert drift_doc["crate"] == drifted_crate
        assert drift_doc["repo_version"] == drifted_ver


def test_install_registers_wb_wesl_check_and_tool_sources(tmp_path: Path) -> None:
    env = _env(tmp_path)
    r_inst = subprocess.run(
        [str(REPO / "install.sh"), "--symlink"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_inst.returncode == 0, r_inst.stdout + r_inst.stderr
    inst_bin = tmp_path / ".local" / "bin" / "wb-wesl-check"
    inst_tools = tmp_path / ".local" / "share" / "factorio-workbench" / "tools" / "wb-wesl-check"
    assert inst_bin.is_symlink()
    assert (inst_tools / "Cargo.toml").is_symlink()
    assert (inst_tools / "src" / "main.rs").is_symlink()

    r_chk = subprocess.run(
        [str(REPO / "install.sh"), "check"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_chk.returncode == 0, r_chk.stdout + r_chk.stderr
    assert "[OK  ] wb-wesl-check" in r_chk.stdout

    r_un = subprocess.run(
        [str(REPO / "install.sh"), "uninstall"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_un.returncode == 0, r_un.stdout + r_un.stderr
    assert not os.path.lexists(inst_bin)
    assert not (tmp_path / ".local" / "share" / "factorio-workbench" / "tools").exists()


def test_cyclic_libraries_and_explicit_empty_entry_points_fail_closed(
    tmp_path: Path, prebuilt_validator_bin_dir: Path
) -> None:
    state_dir = tmp_path / "state"
    _seed_prebuilt_validator(state_dir, prebuilt_validator_bin_dir)
    repo, upstream_root = _setup_sample_wesl_project(tmp_path)
    fake_bin = tmp_path / "fake-cargo-bin"
    _write_fake_cargo_metadata(
        fake_bin,
        packages=_default_metadata_packages(repo, upstream_root),
        workspace_members=["path+file://sky-demo#0.1.0"],
    )
    env = _env(tmp_path, {"WB_STATE": str(state_dir)})
    env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"

    shaders = repo / "shaders" / "bevy"
    # Explicit library declaration via `entry_points = { "ashbreak_grade_slab.wesl" = [] }` in .wb.toml
    (repo / ".wb.toml").write_text(
        '[wesl]\nshader_dir = "shaders/bevy"\npackage_name = "cinderloom"\n\n'
        '[wesl.entry_points]\n"ashbreak_grade_slab.wesl" = []\n"mat1_trimsheet_ext.wesl" = ["vertex", "fragment"]\n',
        encoding="utf-8",
    )
    r_ok = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--no-cache", "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_ok.returncode == 0, r_ok.stdout + r_ok.stderr

    # Add two mutually importing library-only shaders with a deliberate Naga type error;
    # neither is imported by mat1_trimsheet_ext.wesl, so naive rev_deps skipping would miss them!
    (shaders / "cycle_a.wesl").write_text(
        "import cinderloom::cycle_b::val_b;\n"
        "fn val_a() -> f32 {\n    let broken: f32 = vec3<f32>(1.0, 2.0, 3.0);\n    return val_b() + broken;\n}\n",
        encoding="utf-8",
    )
    (shaders / "cycle_b.wesl").write_text(
        "import cinderloom::cycle_a;\n"
        "fn val_b() -> f32 {\n    return 1.0;\n}\n",
        encoding="utf-8",
    )
    r_cyc = subprocess.run(
        [sys.executable, str(WESL_BIN), "--repo", str(repo), "--no-cache", "--json"],
        env=env,
        capture_output=True,
        text=True,
    )
    assert r_cyc.returncode == 1, f"expected cyclic library type error to fail closed: {r_cyc.stdout}"
    cyc_doc = json.loads(r_cyc.stdout)
    assert cyc_doc["ok"] is False

