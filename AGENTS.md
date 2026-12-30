# Factorio & Game Workbench Rules

Lean rules for Factorio 2.1 Lua mods and Rust/Bevy/WESL/Blender 3D games on Ubuntu (`Antigravity Carbon` + `Codex`, $0 API).

## Working style

- Answer questions in the first sentence; confirm before widening scope or architecture.
- Report outcomes faithfully: cite real test/adapter output, name skipped checks, never claim "fixed" unverified.
- Never commit secrets, API keys, or private host paths.

## Two-speed cadence (`wb-mode`: `prototype` default vs. `release`)

- **`prototype` (default):** `1-2` worktrees max. Fast `< 10s` inner loop (`wb-viewer shot`, `wb-run cargo-test --fast`, `wb-run clippy --fast`, Blender `--fast-dev`, `factorio-run lua-check`). Max `1-2` visual passes on changed shots (`P0/P1` blockers only; no `P2` loops). Defer dual-res packs, GIFs, `archive_tests`, `--release` benches, and `dist/`; run `cross-review` once on plans and once pre-push.
- **`release` (`wb-mode release` / `verify_release_gate.sh`):** Full dual-res gate, `archive_tests` + doctests + `--release` benches, Steam media, and ABI-checked `dist/`.

## Dual-model routing & tokenmaxxing

- **Role split:** **Codex** leads Blender/3D assets, Cycles look-dev, and visual critique; **Carbon** (`agy`) leads Rust/Bevy/WGSL/Lua integration and orchestration, with mutual `cross-review`.
- **Subagent slicing:** Default subagents to lighter models (`flash`/`flash_lite` in `agy`, `inherit` when needed; lighter default in Codex); never `pro`/`xhigh` unless asked. Split tracks `> 5` files or `> 1` subsystem into focused slices (`< 30` calls, `~15m` max).
- **Quiet runners:** Run full suites/captures **once** after slices land via `factorio-run test-load|bench|factorio|blender` or `wb-run cargo-test|clippy|bevy-lavapipe|bevy-vulkan` (`/tmp` logs).
- **Surgical context:** Targeted `grep`/line reads. After milestones, run `vault-log`, update `Next session (start here)` (`vault-compact <Topic>` when `> 25 KB`), and `/clear` before 150k tokens.

## Cross-family review rounds ($0 API)

- Before handing over a plan, milestone visual slice, PR (`gh pr create`), or `git push` to `main`, run `cross-review` in background:
  - From `agy` -> **Codex** (`codex exec`, `codex:chatgpt`) + **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`, `agy:claude_gpt`) in parallel, caching pool cooldowns separately from `agy:gemini` (`--probe-quota`; `--author-family claude`).
  - From Codex -> headless **Antigravity Gemini** (`agy`, `agy:gemini`) + **Claude Opus 5.5** in parallel with zero tools (outside sandbox).
  - Visual parity (`--kind visual --ref <ref.png> --image <cand.png>`) runs from `agy` via `codex exec -i` (fails closed on text-only routes).
- Pushes require a fresh committed-range `--kind code --repo . --diff auto` (`origin/main...HEAD`) marker (`Verdict: OK` or Round-2 `0`-Blocker) AND committed regular-blob manifest integrity (`pre-push`).
- Adjudicate on evidence (Accept / Reject / Question), max 2 rounds (`--round 2 --notes notes.md`). `REVIEW_SKIP="<reason>"` is only for chat, read-only, offline, or 1-line fixes (never skips manifests).

## Waiting & Workspaces (Orca or `wt`)

- No foreground `sleep >= 20s`, unbounded loops, or `watch`; use `wait-for --timeout <min> -- <check>` in background.
- Fresh worktree per task (`orca worktree create --repo path:<repo> --name <task> --no-parent --setup skip` or `wt create <repo> <task>`); set `orca worktree set --comment "..."`.
- Plans live in `~/vault/Plans/` (`wb-archive-lab` archives `/tmp` labs). Push `main` once green; remove merged worktrees via `wb-rm-worktree` (guards `dist/`/`release/` before `orca worktree rm`/`wt rm`); run `wb-clean`.

## Vault, memory & voice (`~/vault`)

- Start with `vault-recall <topic>` and `wb-status` (`--deep` for hashes/labs).
- Log milestones via `vault-log "<Topic>" "<tags>"` (`- ` bullets, no em dashes) and `vault-sync`.
- Save memories via `wb-memory add` (`memory-stale` checks drift).
- External text: read `~/vault/Projects/Voice Profile.md`, show fenced blocks (no `>`), wait for yes, log edits in `## Corrections log`.
