---
name: blender-lookdev
description: Use for Blender 5.3 procedural game kits, Cycles look development, trimsheet and cavity bakes, deterministic GLB exports, or visual critique of Bevy captures. For Factorio ortho sheets use blender-sprites.
---

# Cycles study to playable view

## Establish the shot

Start from the Bevy game camera. Lock elevation, ortho width, target, time, seed and exposure across variants. Judge silhouettes, load paths and moving mechanisms at native 1280x800 (Steam Deck) and 1920x1080 play zoom alongside 1:1 macro crops. Leave negative space around hanging loads, moving cargo and hot streams.

Fine serrations disappear at handheld scale. Block bold teeth and pawls before bevels. Follow separate LOD0 and LOD1 tooth budgets, simplifying the distant profile while keeping a dark tooth silhouette against the bright escapement arm. Sweep the full cycle at both LODs. Check visible clearance `>= 0.14u` away from engagement and contact gap `<= 0.015u` at engagement without interpenetration.

## Build for cutaway and contact

- Seat bone and organic ends inside welded metal sleeves or sockets. Weld coincident UV splits on a test copy before contact raytests. Preserve actual through-holes and trace vertical drip and pour rays through the assembled mesh to catch hidden obstructions.
- Split geometry at the cutaway Z plane. Keep upper superstructure nodes strictly above it, including their attachments. Check transformed vertex bounds through motion. Hide the upper group and verify that interior build cells and ports are visible with no floating fragments.

## Protect trim rows and bake cavity

- Inset UVs inside each horizontal trimsheet strip. For a 2048² sheet with eight mips and 128 px rows, keep row-local V in `14..114 px`. Require zero triangles crossing rows. Inspect mip 3 and coarser levels for adjacent material bleed. Generate mips per strip with edge padding where filtering would span rows.
- Match the shader’s vertex contract. For a hemisphere cavity bake, trace 64 seeded rays per vertex and store the unoccluded fraction as `COLOR_0 = (vis, 1.0, ash, wear)`. Assert `min(vis) < 0.95` on cavity-bearing meshes to catch flat, unbaked exports. Check channel ranges and cap darkening on flat cheeks against a reference patch.
- Apply `cavity = 1.0 - R` once in linear HDR. Check that albedo and AO do not duplicate this attenuation. Use one AgX display transform for the scene and composite UI ungraded.

## Check the Cycles study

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

## Preview in prototype mode

With `wb-mode prototype`, pass `--fast-dev --only <id>` to the project exporter for a single asset. Use the worktree’s owner-only `0700` overlay from `wb-viewer overlay-dir`. Mark the preview `"wb_fast_dev_preview": true` so `wb-manifest-sync` and `wb-verify` reject it. Keep previews out of canonical asset directories.

Run `wb-viewer --changed-shots --capture` to inspect only affected cameras. Confirm the new asset loaded. Limit critique to one or two passes, blocking only on P0/P1 functional or readability defects. Record P2 polish for later and skip numeric score loops. Reserve full capture packs for `wb-mode release`.

## Verify canonical exports before committing

Follow the project's writer, axis conversion, units and pivot convention. Seed variation, sort inputs, pin tessellation and bake rays, keep timestamps and absolute paths out of assets. For exporters accepting `--out-dir`, use separate parents so both manifests survive.

```bash
set -e
wb-viewer clear-overlay
labdir=$(mktemp -d /tmp/lookdev.XXXXXXXX)
for run in a b; do
  factorio-run blender --timeout 300 -b --factory-startup --python-exit-code 1 \
    -P "$exporter" -- --out-dir "$labdir/$run/assets/glb"
done
wb-glb-check "$labdir/a/assets/glb" --repeat "$labdir/b/assets/glb" --trim
diff -rq "$labdir/a" "$labdir/b"
```

- `wb-glb-check` accepts one self-contained GLB or a flat directory. It reports Khronos errors, warning counts and triangles. Optional `--repeat` compares GLB filenames and SHA-256. Optional `--trim` requires POSITION, NORMAL, TEXCOORD_0, TANGENT and COLOR_0 on every primitive. Use `gltf_validator -o -a "$file" > "$labdir/report.json"` for details without dirtying the asset tree.
- Require byte-identical passes, including the producer manifests. Check node names, pivots, LOD budgets, motion and bake constraints separately. Install the verified canonical outputs with their producer records. Stage the changed GLBs and complete producer records together, then run `wb-manifest-sync --write --staged` to reconcile all referencing JSON and `SHA256SUMS` manifests atomically. Inspect the staged diff and run `wb-verify` on the committed tree.
- Use `ktx validate "$texture"` and `ktx info "$texture"` to check format, dimensions and mip count. Decode albedo sRGB once. Keep normal and ORM data linear.
- Optional upstream tools on PATH come from [Khronos gltf_validator](https://github.com/KhronosGroup/glTF-Validator/releases/tag/2.0.0-dev.3.10) and [KTX Software](https://github.com/KhronosGroup/KTX-Software/releases/tag/v4.4.2). Keep KTX bin and lib together and link the executables into the user bin directory.

## Critique the game frame

Use the project's capture arguments with `wb-run bevy-vulkan --timeout 300 -- <command>` for hardware and `wb-run bevy-lavapipe --timeout 300 -- <command>` for software CI. Confirm `verified=true`, selected adapter, fresh frame count and native dimensions. Check that the binary and assets belong to the intended checkout when Cargo targets are shared. Only use hardware runs for GPU timings.

```bash
wb-art-board --out "$labdir/board" "$reference" "$candidate"
```

Open contact.png, then the numbered previews at 1:1. Lanczos fits inside 1920×1080 and 1280×800 without upscaling or cropping. Capture both native sizes in engine to judge HUD reflow, aspect changes and occlusion. The sheet reports P5/50/95 and dark/bright shares on the source display RGB with Rec.709 weights, excluding zero alpha. Inspect local contrast where silhouettes cross and check highlight detail by eye. Use project photometric tests for thresholds.

For visual cross-review use the image-capable route from Carbon with `cross-review --kind visual --goal "$goal" --ref "$reference" --image "$candidate"`. Keep reference first. Archive selected PNGs, scripts and rebuild notes via `wb-archive-lab --dry-run "$labdir" "$dest"` then repeat without `--dry-run` for a new destination under `~/vault/Plans/`. EXR and NPY scratch files are excluded.
