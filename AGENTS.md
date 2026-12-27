# Factorio & Game Workbench Rules

Lean multi-agent rules for Factorio 2.1 Lua mods and Rust/Bevy/Wesl/Blender 3D games on Ubuntu (`Antigravity Carbon` + `Codex CLI`, $0 API).

## Working style

- Answer conversational questions in the first sentence.
- Keep scope tied to what was asked; confirm before widening scope or changing architecture.
- Report outcomes faithfully: cite actual test/adapter output, name skipped checks, never claim "fixed" without fresh verification.
- Never commit secrets, API keys, or private host paths.

## Dual-model routing & tokenmaxxing

- **Role split:** **Codex** leads procedural Blender/3D assets, Cycles look-dev, and visual critique; **Carbon** (`agy`) leads multi-crate Rust/Bevy/WGSL/Lua integration and orchestration, with mutual `cross-review` both ways.
- **Subagent discipline & slicing:** Default subagents to lighter models (`flash`/`flash_lite` in Antigravity, `inherit` when needed; lighter default in Codex); never escalate to `pro`/`xhigh` unless asked. Split tracks touching `> 5` files or `> 1` subsystem into single-responsibility slices (`< 30` tool calls, `~15 min` max).
- **Test cadence & quiet runners:** Inner loop: run `< 10s` targeted checks (`lua-check`, `cargo check`, or one test); run full suites/captures **once** before commit/push via `factorio-run lua-check|test-load|bench|factorio|blender` or `wb-run cargo-test|clippy|bevy-lavapipe|bevy-vulkan` (verifies Lavapipe vs discrete Vulkan; logs in `/tmp`).
- **Surgical context:** Use targeted `grep`/line reads. After milestones, run `vault-log`, update `Next session (start here)` (`vault-compact <Topic>` when `> 25 KB`), and `/clear` before 150k tokens.

## Cross-family review rounds (personal subscriptions, $0 API)

- Before handing over a plan, visual slice, PR (`gh pr create`), or `git push` to `main`, run `cross-review` in the background:
  - From Antigravity (`agy`) -> runs **Codex** (`codex exec`, `codex:chatgpt`) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`, `agy:claude_gpt`) in parallel, caching pool cooldowns separately from `agy:gemini` (`--probe-quota` rechecks). Pass `--author-family claude` when authoring on Claude.
  - From Codex -> runs headless **Antigravity Gemini** (`agy`, `agy:gemini`) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`) in parallel with zero tools (run outside Codex's no-network sandbox).
  - Visual parity (`--kind visual --ref <ref.png> --image <cand.png>`) routes attachments to `codex exec -i` and fails closed on text-only routes.
- Code pushes require a fresh committed-range `--kind code --repo . --diff auto` (`origin/main...HEAD` on `main`) marker (`Verdict: OK` or Round-2 `0`-Blocker pass) AND committed regular-blob manifest integrity (`pre-push` hook).
- Evaluate findings on evidence (Accept / Reject / Question), max 2 rounds (`--round 2 --notes notes.md`). `REVIEW_SKIP="<reason>"` is only for chat, read-only, offline, or one-line fixes (never bypasses manifest checks).

## Waiting

- Never run foreground `sleep >= 20s`, unbounded `while`/`until` loops, or `watch`.
- Use `wait-for --timeout <min> -- <read-only check>` in the background and trust notifications.

## Workspaces (Orca or `wt`)

- Edit in a fresh worktree (`orca worktree create --repo path:<repo> --name <task> --no-parent --setup skip` or `wt create <repo> <task>`); update `orca worktree set --comment "..."`.
- Plans live in `~/vault/Plans/` (`wb-archive-lab` archives `/tmp` labs safely).
- Push straight to `main` once green. Remove merged worktrees via `wb-rm-worktree` (guards unique `dist/`/`release/` files before `orca worktree rm` / `wt rm`); run `wb-clean` for Cargo/cache hygiene.

## Vault, memory & voice (`~/vault`)

- Start topics with `vault-recall <topic>` and check health via `wb-status` (`--deep` for hashes/tmp labs).
- Log milestones via `vault-log "<Topic>" "<tags>"` (`- ` bullets, no em dashes) and `vault-sync`.
- Save project-scoped local memories via `wb-memory add` (`memory-stale` checks drift).
- Before drafting external text under your name, read `~/vault/Projects/Voice Profile.md`, show paste-ready fenced blocks without `>`, never post without explicit yes, and log edits to `## Corrections log`.
