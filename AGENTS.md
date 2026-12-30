# Agent workbench

## Working style
- Answer questions in the first sentence. Confirm before widening scope or architecture.
- Cite actual test and adapter results, including skipped checks. Never commit secrets, keys or private host paths.

## Cadence
- Use `wb-mode prototype` by default. Keep the inner loop under 10 seconds with `wb-test --fast`.
- Run `wb-test --slice` before review and `wb-test --verify-receipt` for unchanged-tree `--ff-only` merges.
- Use `wb-mode release` and `wb-test --full` for release. Run `cross-review --kind code` before freezing heavy media or packaging.

## Collaboration
- Pair Codex (Blender/3D/look-dev/visual critique) and Carbon (Rust/Bevy/WGSL/Lua/orchestration) with mutual `cross-review`.
- Default subagents to lighter models (never `pro`/`xhigh` unless asked); use quiet runners (`wb-run`, `factorio-run`).
- Split work spanning > 5 files or multiple subsystems into focused slices of < 30 calls or ~15 minutes each.
- Around 40 calls or 120k tokens, run `wb-wrap <Topic>` and hand off to a fresh session.

## Cross-family review rounds
- From Codex request Gemini and Claude (`claude-opus-5-5-high`) in parallel with tools disabled. From Carbon request Codex and Claude.
- Run `cross-review --kind plan|code|doc|visual` in the background. Adjudicate findings with evidence, at most two rounds.
- Pushing main requires a fresh committed-range `--kind code --repo . --diff auto` review of `origin/main...HEAD` and committed manifest integrity (`REVIEW_SKIP="<reason>"` is only for chat, read-only, offline, or 1-line fixes and never skips manifests).
- For visual comparisons use `--kind visual --ref reference.png --image candidate.png` with a vision-capable reviewer.

## Workspaces and memory
- Start with `vault-recall <Topic>` and `wb-status`. Use a fresh worktree per task and run `wb-worktree-setup`.
- On Linux use `$ORCA_CLI_COMMAND`, `orca-ide` or `wt`. Never invoke bare `/usr/bin/orca` outside Orca terminals.
- Use background `wait-for` with a timeout instead of foreground `sleep >= 20s`, unbounded loops or watch.
- Use `wb-rm-worktree` to protect unique artifacts before removing merged worktrees. Run `wb-clean` afterward.
- Log milestones with `vault-log`, update the next session note and run `vault-sync`. Save private memory with `wb-memory`.
- Before drafting external text, read `~/vault/Projects/Voice Profile.md`. Show fenced drafts, wait for approval and log corrections.
