---
name: factorio-2-1-dev
description: "Factorio 2.1 mod and scenario development conventions: Lua 5.2 pre-flight checks, headless testing (--test-scenario, --scenario2map, --benchmark), pure Lua sim separation, UPS discipline, and calibrated 45-deg ortho Blender RTX Cycles sprite rendering."
---

# Factorio 2.1 Mod & Scenario Development

## Architecture & Factorio 2.1 gotchas

1. **Separate pure Lua simulation from Factorio runtime bindings.**
   - Keep core simulation logic in pure Lua modules (`sim.lua`) with injected world/RNG so unit tests run in milliseconds via plain `lua5.2`.
   - Store only plain serializable tables in `storage` (Factorio 2.x replaced `global` with `storage`). Never store closures or metatables in `storage`.
2. **Lua 5.2 syntax & Factorio sandbox rules.**
   - Factorio runs **Lua 5.2**: never use Lua 5.3/5.4 syntax (`//` integer division -> `math.floor(a / b)`, bitwise `& | ~ << >>` -> `bit32.*`, `<const>`).
   - `os.*`, `io.*`, and `math.randomseed` do not exist in Factorio's Lua sandbox (calls error immediately). Factorio replaces `math.random` with its own deterministic RNG (fixed seed in data stage, map RNG at runtime); use `game.create_random_generator` when you need an isolated deterministic RNG stream.
   - Run `factorio-run lua-check <mod-dir>` first: compiles every `.lua` file with `luac5.2 -p` and flags `global.` and unavailable sandbox APIs (`os.*`, `io.*`, `math.randomseed`) in ~50 ms.
3. **Respect UPS from tick one.**
   - Budget per-tick work (process at most N entities/cells per tick via a queue or modulo stride).
   - Measure real `ms/tick` via headless `--benchmark` against a representative baseline save (`factorio-run bench <mod-dir> --save <save.zip>` or `--scenario <mod/name>`); never guess UPS cost.
4. **Factorio 2.1 specifics (verified):**
   - Spoilage without `space-age` content mod works via `"spoiling_required": true` in `info.json` (engine feature; free public headless server ships `base` only).
   - Offshore pumps in 2.1 can keep pumping after their intake tile becomes land; scan nearby pumps after tile changes and set `disabled_by_script` if needed.
   - `data.lua` has no `io`/`os` directory listing. Use build-stage manifests for dynamic scenario/module registration.

## Use the lab first

`~/code/factorio-agent-lab` (cloned by the bootstrap, `lab` on PATH) has the tested workbench: `lab test`,
`lab lint`, `lab render`, `lab api`, plus the skills `factorio-2-1-api`, `headless-testing` and
`blender-sprites` (installed next to this one). Prefer them over hand-rolled commands:

```bash
lab api class LuaEntity disabled_by_script     # shipped 2.1 reference; never trust 2.0 memory
lab new-scenario my-idea && lab test my-idea --no-bench
lab render pulse-forge art/anvil.py --footprint 2x2 --quick   # OptiX/CUDA on NVIDIA, Metal on macOS
```

In `prototype`, use `lab test --changed-since main --no-bench` for committed scenario changes in inner and slice loops (2 Factorio launches per slug versus 10). `wb-test --slice` passes the affected slugs directly, including staged, unstaged and untracked scenarios. When invoking `lab test` manually, name uncommitted slugs explicitly. Reserve paired UPS benchmarks (`lab test --all` or `lab bench`) for `wb-test --full` and release gates.

For your own mod: `sys.path.insert(0, os.path.expanduser("~/code/factorio-agent-lab/workbench"))` and use
`test_runner.run_mod`, `test_runner.load_data_stage` and `art/` (`camera`, `cycles_gpu`, `pack`).

Traps verified on 2.1.25 while building the lab:
- `--test-ticks N` without `script.finish_test` exits **0**; require the "Test passed at tick" log line.
- `--scenario2map MOD/NAME` writes `<write-data>/saves/MOD/NAME.zip`; `--benchmark` timings go to stdout only.
- Headless Factorio never loads sprites: wrong frame counts pass. Check specs against PNGs (`lab test` does).
- `game.players` is a custom table: `pairs`, not `ipairs`.
- Blender has a builtin Python module named `gpu`: never name your own helper `gpu.py`.

## Headless test loop (quiet, token-efficient)

Always run Factorio in an isolated temp `write-data` dir so your real saves/mods are never touched, and use `factorio-run` so verbose engine logs stay in `/tmp` while PASS/FAIL, timing, and full Lua stack tracebacks are preserved:

```bash
# 1. Fast 50ms Lua 5.2 syntax + Factorio 2.x/sandbox static check
factorio-run lua-check mod/my-mod

# 2. One-command isolated mod load + map creation check (auto-disables DLC if `! space-age`)
factorio-run test-load mod/my-mod

# 3. One-command isolated UPS benchmark against a baseline save or scenario
factorio-run bench mod/my-mod --save baseline.zip --ticks 1000 --runs 3
factorio-run bench mod/my-mod --scenario my-mod/my-scenario --ticks 1000 --runs 3

# 4. Native Factorio 2.1 headless scenario test (exits 0 when script.finish_test(true) is called)
factorio-run factorio --timeout 180 -c "$TMP/config.ini" --mod-directory "$TMP/mods" --test-scenario my-mod/my-scenario --test-arg test --test-ticks 3600

# 5. Manual scenario -> save + UPS benchmark
factorio-run factorio -c "$TMP/config.ini" --mod-directory "$TMP/mods" --scenario2map my-mod/my-scenario
factorio-run factorio -c "$TMP/config.ini" --mod-directory "$TMP/mods" --benchmark "$SAVE" --benchmark-ticks 1000 --benchmark-runs 3
```

## Calibrated Blender ortho sprites (NVIDIA OptiX/CUDA optimized)

- **Camera:** Plain 45° orthographic camera (`tilt_deg = 45.0`, `square_ground = false`, `depth_stretch = 1.0`), 1 Blender unit = 1 Factorio tile.
- **Lighting:** Sun direction `[1.0, 0.0, -1.1]`, energy `3.2`, transparent film, Cycles denoised.
- **GPU backend on Ubuntu NVIDIA laptops:**
  - Never hardcode `METAL` (if an existing mod script like `art/lib/camera.py` hardcodes `METAL`, update it to use `blender_gpu.configure_cycles`).
  - Import `~/.local/share/factorio-workbench/lib/blender_gpu.py` and call `blender_gpu.configure_cycles(scene, samples=64, persistent_data=True, sprite_bounces=True)` — picks **OPTIX** (RTX RT cores + OptiX denoiser) -> **CUDA** -> **HIP** -> **METAL** -> **CPU**, disables hybrid CPU bottlenecking, keeps BVH/textures in VRAM across animation/direction frames (`persistent_data=True`), and trims diffuse/glossy ray bounces (`sprite_bounces=True`, keeping transmission/transparent at 8 for glass).
  - Run `blender-gpu-check` once to confirm Blender sees `OPTIX` or `CUDA`. (Use official Blender via `snap install blender --classic` or blender.org tarball; Ubuntu's `apt` Blender often omits OptiX/CUDA kernels.)
- **Packing:** Render at 2x target resolution (128 px/tile) and LANCZOS-downscale 2x to Factorio HR (64 px/tile). Keep sprite sheets <= 4096px wide/tall. Generate pure-black alpha shadows + 64x64 icons + tile-grid preview PNG/GIFs.
- Run Blender through `factorio-run blender -b -P <script.py> -- <args>` so Cycles sample logs don't burn context tokens (no timeout by default; pass leading `--timeout SEC` before `--` if desired).
