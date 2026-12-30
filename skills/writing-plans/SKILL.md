---
name: writing-plans
description: Use after a design doc is approved (or for any multi-step engineering task) to turn requirements into a concise, verifiable step-by-step implementation plan before touching code.
---

# Writing Plans

Save plans to `~/vault/Plans/YYYY-MM-DD-<topic>-plan.md`. For medium multi-step tasks with clear product architecture, use **one Design+Plan** document covering the design decisions and tasks. Run `cross-review --kind plan` once and seek one approval for both. Reuse an approved combined document from brainstorming.

Each task in the plan must specify:
- **Files:** exact paths to create or modify.
- **Behavior:** crisp description of what changes and why.
- **Verification:** exact command to run (e.g. `pytest -q`, `lua tests/lua/test_sim.lua`, `factorio-run factorio --test-scenario ...`) and expected pass condition.

Rules:
- Keep steps atomic and ordered so tests stay green between steps.
- Prefer minimal dependencies and reuse existing patterns.
- Run `cross-review --kind plan` once before presenting a non-trivial plan for approval.

## Release gate order

1. **Fresh slice certification (after edits):** Run `wb-test --slice --json` and require BOTH exit code `0` AND a non-null `"receipt"` path (with integer `"run_seq"`) in that invocation's own JSON output (missing receipts or `"receipt": null` from non-certifying dirty/filtered/autoload runs never satisfy the gate, even if an older cached receipt exists on disk). **Coordinator unchanged-tree reuse (separate fast-forward path):** After a clean `git merge --ff-only`, coordinators may reuse an already-minted receipt for identical tree bytes and environment via `wb-test --verify-receipt --min-tier slice --base <pre_merge_oid>`. Run `cross-review --kind code` and resolve findings before 24-shot dual-resolution captures, Steam GIF/WebM loops, `--release` benchmarks or `dist/` archives. Immediately before starting captures on a clean tree, run `media_sha=$(git rev-parse --verify HEAD)` (requiring command success) and verify `HEAD` and `git status --porcelain` remain unchanged when captures finish so generated media is bound to that exact commit OID.
2. Any later commit touching compiled crate or engine code, `Cargo.*`, `assets/**`, `shaders/**` or packaging scripts invalidates the archives. Rebuild `dist/` and rerun `--smoke`.
3. Regenerate captures and media unless **every** path in `git diff --no-renames --name-only -z <media_sha>..HEAD` is a non-executable documentation file (`README.md`, `CHANGELOG.md`, `LICENSE*`, `docs/**/*.{md,rst,adoc}`, `.github/*.md`, or `.github/ISSUE_TEMPLATE/**`) and touches no executable scripts, workflows, generators, build, packaging, or capture inputs.
4. Always require a verified full-tier receipt via `wb-test --verify-receipt --min-tier full --base <pre_merge_oid>` (minted by a clean certifying `wb-test --full --base <pre_merge_oid>` run for the final HEAD tree and environment, omitting `--base` only when `origin/main` still identifies the pre-merge integration base; missing receipts and non-certifying exit-0 runs never satisfy the gate), a fresh committed-range `cross-review --kind code --repo . --diff auto` marker, and a passing `wb-verify` manifest check for the final pushed HEAD.
