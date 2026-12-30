---
name: rust-bevy-wesl
description: "Use for Bevy 0.20+ games with native WESL 0.6+ shaders, deterministic Rust simulation, versioned saves, allocation-free render snapshots or GPU performance work."
---

# Deterministic simulation and Bevy rendering

Read the repo’s `AGENTS.md` for material limits, reference shots, tolerances and
hardware budgets. Check `.wb.toml` for shader variants and camera coverage.

## Keep simulation and saves portable

- Keep simulation, data and telemetry crates pure Rust with `#![forbid(unsafe_code)]`.
  Audit their dependency trees for zero `bevy*`, `wgpu*`, `steamworks*` or `bincode`
  dependencies. Put engine, platform and GPU adapters on the application side.
- Advance fixed ticks in stable entity order. Use fixed-seed RNGs, persist their
  state and compare replay hashes across a save/load boundary.
- Give each binary save an explicit header with magic, version, payload length
  and checksum. Reject unsupported versions and oversized lengths before allocating.
  Verify the checksum, then decode a bounded `postcard` slice into the version’s
  schema. Cap collection sizes during decoding and reject trailing bytes.
  Freeze fixtures per version and test migration, truncation and corruption.

## Bridge ticks to frames

- After each topology change, size reusable `SnapshotBuf` storage for the new
  maximum. Refill in place each tick and borrow read-only slices per frame.
  Run a counting-allocator benchmark over warmed, fixed-topology updates and
  snapshot extraction. Require zero heap allocations per tick.
- For a three-layer `R8Uint` shade/ecology grid, pack one byte per cell with
  `bytes_per_row == width` and `rows_per_image == height`. Call `write_texture`
  only for a new generation or a replaced GPU image. If Bevy has yet to prepare
  the `Image`, retry next frame. Mark it uploaded only after issuing the write.
  Use integer `textureLoad` in WESL with explicit cell and layer bounds.

## Keep material passes consistent

- Use native `import` and `@if`/`@else` throughout local WESL. Eliminate
  `naga_oil` directives such as `#import` and `#ifdef`. Keep a tight cap on
  runtime material families and share one grading and lighting library module.
- Apply camera-cutaway fragment discard only to camera passes. Keep upper roofs
  in the directional shadow prepass so hidden structures still ground the scene.
- For layer glass or X-ray views with reverse-Z and `Msaa::Sample4`, larger
  depth is nearer. Compare each depth sample separately, composite the covered
  samples and resolve color afterward. A single depth for all four loses edge
  coverage. Depth-test particle billboards with depth writes disabled.
- At wide ortho zoom, grazing cliffs can thrash the L2 cache with 3D LUT reads.
  Compute screen-space derivatives of continuous lookup coordinates before
  branching. Test the signed pixel footprint against the valid range and take
  an analytic fallback outside it, skipping `textureSampleLevel` entirely.
  Check 1-bay pixel parity against the reference at Gate A. At Gate B
  measure 300 frames on verified hardware and compare p95 to the repo budget.

## Choose the loop

Start with `wb-mode prototype`. Treat the times below as warm-loop targets.

- **Shader or asset edit** — Run `wb-wesl-check` for static WESL and Naga
  validation (< 1s), then `wb-viewer --changed-shots --capture`. Reuse the
  hardware Vulkan daemon over its Unix domain socket. Compile the disk overlay
  under `#[cfg(debug_assertions)]`. Confirm fresh frames for each affected
  camera and fix reload errors before judging images.
- **Rust edit** — Run `wb-test --fast` (< 10s). Link Bevy statically with
  `mold` and set `SCCACHE_BASEDIRS_GIT_ROOT=1`. Keep `bevy/dynamic_linking`
  off across builds to avoid changing the feature graph.
- **Before review** — Run `wb-test --slice` once, then `cross-review --kind code`.
- **Release only** — Switch to `wb-mode release` for `wb-test --full`, full
  dual-resolution capture packs, Lavapipe photometric luma gates, `--release`
  zero-allocation and hardware GPU p95 benchmarks, and `dist/` archives.
