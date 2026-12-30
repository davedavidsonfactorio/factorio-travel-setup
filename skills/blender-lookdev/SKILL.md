---
name: blender-lookdev
description: Use for Blender 5.3 procedural game kits, Cycles look development, trimsheet and cavity bakes, deterministic GLB exports, or visual critique of Bevy captures. For Factorio ortho sheets use blender-sprites.
---

# Cycles study to playable view

## Establish the shot

Start from the game camera. Lock elevation, ortho width, target, time, seed and exposure across variants. Check silhouette and load paths at play zoom before bevels. Leave negative space around hanging loads, moving cargo and hot streams. Put a close-up next to the playable view to diagnose which details survive.

Use `blender-gpu-check` to see backend and denoiser. The probe configures its own process. In the actual Blender script, after any factory reset, use the installed helper on the active scene.

```python
import bpy, sys
from pathlib import Path
sys.path.insert(0, str(Path.home() / ".local/share/factorio-workbench/lib"))
import blender_gpu

scene = bpy.context.scene
backend = blender_gpu.configure_cycles(scene, samples=6)
print("CYCLES_SELECTED:", backend, scene.cycles.denoiser, flush=True)
```

Try 1280 wide for blocking. Render related views in one process to reuse persistent data. Log color transform, look, lens or ortho scale and light settings. For weather variants, reuse depth and beauty passes until geometry, camera or lighting changes. Keep linear EXRs separate from graded display PNGs.

```bash
factorio-run blender --timeout 300 -b --factory-startup --python-exit-code 1 -P study.py -- "$out"
```

Check the full log for the backend and confirm fresh outputs. Blender needs the exit flag **before** the script to propagate Python exceptions.

## Export and inspect

Follow the project's writer, axis conversion, units and pivot convention. Seed variation, sort inputs, pin tessellation and bake rays, keep timestamps and absolute paths out of assets. For exporters accepting `--out-dir`, use separate parents so both manifests survive.

```bash
set -e
labdir=$(mktemp -d /tmp/lookdev.XXXXXXXX)
for run in a b; do
  factorio-run blender --timeout 300 -b --factory-startup --python-exit-code 1 \
    -P "$exporter" -- --out-dir "$labdir/$run/assets/glb"
done
wb-glb-check "$labdir/a/assets/glb" --repeat "$labdir/b/assets/glb" --trim
diff -rq "$labdir/a" "$labdir/b"
```

- `wb-glb-check` accepts one self-contained GLB or a flat directory. It reports Khronos errors, warning counts and triangles. Optional `--repeat` compares GLB filenames and SHA-256. Optional `--trim` requires POSITION, NORMAL, TEXCOORD_0, TANGENT and COLOR_0 on every primitive. Use `gltf_validator -o -a "$file" > "$labdir/report.json"` for details without dirtying the asset tree.
- Check game-specific constraints separately. Verify node names, pivots, clearance through motion, LOD budgets, trim row bleed through mips and channel ranges against the shader. Skyfoundry R33 uses COLOR_0.r for cavity visibility. Cinderloom has different motion masks. Check for flat bakes and double application of AO. Compare manifest hashes after regeneration and run `wb-verify` on the committed tree.
- Use `ktx validate "$texture"` and `ktx info "$texture"` to check format, dimensions and mip count. Decode albedo sRGB once. Keep normal and ORM data linear.
- Optional upstream tools on PATH come from [Khronos gltf_validator](https://github.com/KhronosGroup/glTF-Validator/releases/tag/2.0.0-dev.3.10) and [KTX Software](https://github.com/KhronosGroup/KTX-Software/releases/tag/v4.4.2). Keep KTX bin and lib together and link the executables into the user bin directory.

## Critique the game frame

Use the project's capture arguments with `wb-run bevy-vulkan --timeout 300 -- <command>` for hardware and `wb-run bevy-lavapipe --timeout 300 -- <command>` for software CI. Confirm `verified=true`, selected adapter, fresh frame count and native dimensions. Check that the binary and assets belong to the intended checkout when Cargo targets are shared. Only use hardware runs for GPU timings.

```bash
wb-art-board --out "$labdir/board" "$reference" "$candidate"
```

Open contact.png, then the numbered previews at 1:1. Lanczos fits inside 1920×1080 and 1280×800 without upscaling or cropping. Capture both native sizes in engine to judge HUD reflow, aspect changes and occlusion. The sheet reports P5/50/95 and dark/bright shares on the source display RGB with Rec.709 weights, excluding zero alpha. Inspect local contrast where silhouettes cross and check highlight detail by eye. Use project photometric tests for thresholds.

For visual cross-review use the image-capable route from Carbon with `cross-review --kind visual --goal "$goal" --ref "$reference" --image "$candidate"`. Keep reference first. Archive selected PNGs, scripts and rebuild notes via `wb-archive-lab --dry-run "$labdir" "$dest"` then repeat without `--dry-run` for a new destination under `~/vault/Plans/`. EXR and NPY scratch files are excluded.
