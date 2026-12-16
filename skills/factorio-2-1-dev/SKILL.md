---
name: factorio-2-1-dev
description: Factorio 2.1 mod and scenario development conventions: headless testing (--test-scenario, --scenario2map, --benchmark), pure Lua sim separation, UPS discipline, and calibrated 45-deg ortho Blender sprite rendering.
---

# Factorio 2.1 Mod & Scenario Development

## Architecture rules

1. **Separate pure Lua simulation from Factorio runtime bindings.**
   - Keep core simulation logic in pure Lua modules (`sim.lua`) with injected world/RNG so unit tests run in milliseconds via plain `lua`.
   - Store only plain serializable tables in `storage` (Factorio 2.x replaced `global` with `storage`). Never store closures or metatables in `storage`.
2. **Respect UPS from tick one.**
   - Budget per-tick work (e.g., process at most N entities/cells per tick via a queue or modulo stride).
   - Measure real `ms/tick` via headless `--benchmark` against a baseline save; never guess UPS cost.
3. **Factorio 2.1 specifics (verified):**
   - `storage` (not `global`).
   - Spoilage without `space-age` content mod works via `"spoiling_required": true` in `info.json` (engine feature; free public headless server ships `base` only).
   - Offshore pumps in 2.1 can keep pumping after their intake tile becomes land; scan nearby pumps after tile changes and set `disabled_by_script` if needed.
   - `data.lua` has no `io`/`os` directory listing. Use build-stage manifests for dynamic scenario/module registration.

## Use the lab first

`~/code/factorio-agent-lab` (cloned by the bootstrap, `lab` on PATH) has the tested workbench: `lab test`,
`lab lint`, `lab render`, `lab api`, plus the skills `factorio-2-1-api`, `headless-testing` and
`blender-sprites` (installed next to this one). Prefer them over hand-rolled commands:

```bash
lab api class LuaEntity disabled_by_script     # shipped 2.1 reference; never trust 2.0 memory
lab new-scenario my-idea && lab test my-idea   # sandbox scenario: in-engine test + UPS delta
lab render pulse-forge art/anvil.py --footprint 2x2 --quick   # OptiX/CUDA on NVIDIA, Metal on macOS
```

For your own mod: `sys.path.insert(0, os.path.expanduser("~/code/factorio-agent-lab/workbench"))` and use
`test_runner.run_mod`, `test_runner.load_data_stage` and `art/` (`camera`, `cycles_gpu`, `pack`).

Traps verified on 2.1.25 while building the lab:
- `--test-ticks N` without `script.finish_test` exits **0**; require the "Test passed at tick" log line.
- `--scenario2map MOD/NAME` writes `<write-data>/saves/MOD/NAME.zip`; `--benchmark` timings go to stdout only.
- Headless Factorio never loads sprites: wrong frame counts pass. Check specs against PNGs (`lab test` does).
- `game.players` is a custom table: `pairs`, not `ipairs`.
- Blender has a builtin Python module named `gpu`: never name your own helper `gpu.py`.

## Headless test loop (quiet, token-efficient)

Always run Factorio in an isolated temp `write-data` dir so your real saves/mods are never touched, and use `factorio-run` to keep logs out of context:

```bash
# Resolve local Factorio binary (Steam or ~/.local/opt/factorio)
factorio-run which

# Native Factorio 2.1 headless scenario test (exits 0 when script.finish_test(true) is called)
factorio-run factorio -c "$TMP/config.ini" --mod-directory "$TMP/mods" \
  --test-scenario my-mod/my-scenario --test-arg test --test-ticks 3600

# Convert scenario to save + UPS benchmark
factorio-run factorio -c "$TMP/config.ini" --mod-directory "$TMP/mods" --scenario2map my-mod/my-scenario
factorio-run factorio -c "$TMP/config.ini" --mod-directory "$TMP/mods" \
  --benchmark "$SAVE" --benchmark-ticks 1000 --benchmark-runs 3
```

## Calibrated Blender ortho sprites (NVIDIA OptiX/CUDA optimized)

- **Camera:** Plain 45° orthographic camera (`tilt_deg = 45.0`, `square_ground = false`, `depth_stretch = 1.0`), 1 Blender unit = 1 Factorio tile.
- **Lighting:** Sun direction `[1.0, 0.0, -1.1]`, energy `3.2`, transparent film, Cycles denoised.
- **GPU backend on Ubuntu NVIDIA laptops:**
  - Never hardcode `METAL` (if an existing mod script like `art/lib/camera.py` hardcodes `METAL`, update it to use `blender_gpu.configure_cycles`).
  - Import `~/.local/share/factorio-workbench/lib/blender_gpu.py` and call `blender_gpu.configure_cycles(scene, samples=64)` — it picks **OPTIX** (RTX RT cores + OptiX denoiser) -> **CUDA** -> **HIP** -> **METAL** -> **CPU**, disables CPU hybrid bottlenecking on RTX, and turns on adaptive sampling (`0.02`).
  - Run `blender-gpu-check` once to confirm Blender sees `OPTIX` or `CUDA`. (Use official Blender via `snap install blender --classic` or blender.org tarball; Ubuntu's `apt` Blender often omits OptiX/CUDA kernels.)
- **Packing:** Render at 2x target resolution (128 px/tile) and LANCZOS-downscale 2x to Factorio HR (64 px/tile). Keep sprite sheets <= 4096px wide/tall. Generate pure-black alpha shadows + 64x64 icons + tile-grid preview PNG/GIFs.
- Run Blender through `factorio-run blender -b -P <script.py> -- <args>` so Cycles sample logs don't burn context tokens.
