# Factorio Workbench Rules

Personal, lean agent rules for Factorio 2.1 mod/scenario development on Ubuntu (Antigravity CLI + Codex CLI).

## Working style

- Answer conversational questions in the first sentence.
- Keep scope tied to what was asked; confirm before widening scope or changing architecture.
- Report outcomes faithfully: cite actual test output, name any skipped check, never claim "fixed" without running verification.
- Never commit secrets or API keys.

## Tokenmaxxing & performance

- **Subagent discipline:** Default subagents to lighter models (`flash` / `flash_lite` in Antigravity, or `inherit` when full capability is needed; in Codex, keep the default/lighter model and normal reasoning effort). Never escalate to `pro` or `xhigh` effort unless explicitly asked. Keep subagents focused and short (< 30 tool calls).
- **Short sessions:** After each milestone (design approved, feature green, PR opened), run `vault-log`, update the project's `Next session (start here)` block, and start a fresh session (`/clear`) instead of letting context grow past 150k tokens.
- **Fast local feedback:** Run `factorio-run lua-check <mod-dir>` (50 ms Lua 5.2 + 2.x check) before launching Factorio; use `factorio-run test-load` / `factorio-run bench` / `factorio-run factorio` / `factorio-run blender` so verbose logs stay in `/tmp` while PASS/FAIL, timing, and full stack tracebacks enter context.
- **Read surgically:** Use targeted `grep` / line-range reads instead of dumping whole logs or huge files.

## Cross-family review rounds (personal subscriptions, $0 API)

- Before handing over a design doc, implementation plan, or opening a PR (`gh pr create`), run `cross-review`:
  - From Antigravity CLI (`agy`) -> automatically runs **Codex** (`codex exec`, ChatGPT Plus subscription) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`, Antigravity's separate `Claude and GPT models` quota pool) **in parallel** across isolated read-only sandboxes, auto-skipping either reviewer if it hits a subscription usage/quota limit (pass `--author-family claude` if the authoring session itself is running Claude).
  - From Codex CLI -> automatically runs headless **Antigravity Gemini** (`agy`) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`) **in parallel** across Antigravity's two quota pools (zero tools allowed; run `cross-review` with escalated permissions outside Codex's no-network sandbox so `agy` can reach Google and write the review marker).
- Run `cross-review` in the background (`--kind plan|code|doc --goal "..." --file ...` or `--diff auto`).
- Check every finding on evidence (Accept / Reject / Question). At most 2 rounds (`--round 2 --notes notes.md`).
- Skip only for chat answers, read-only work, offline travel, or one-line fixes (`REVIEW_SKIP="<reason>"`).

## Waiting

- Never run foreground `sleep >= 20s`, unbounded `while`/`until` loops, or `watch`.
- Use `wait-for --timeout <min> -- <read-only check>` in the background (exits on condition, fail-match, stall, or timeout; ends with `RESULT: ...`).
- Trust background notifications; do not poll output files.

## Workspaces (Orca or `wt`)

- Repo edits go in a fresh worktree, never directly on a stale main clone:
  - If `orca` is installed: `orca worktree create --repo path:<repo> --name <task> --no-parent --setup skip` and keep status current with `orca worktree set --comment "..."`.
  - Otherwise on Ubuntu: `wt create <repo> <task>` and `wt set <task> --comment "..."` (`wt list`, `wt path`, `wt prune`).
- Specs and plans live in `~/vault/Plans/` (or `~/code/plans/`), never committed to mod zips unless asked.
- **Always push when green:** once tests and `cross-review` pass, push straight to `main` (or the active working branch) without asking; never leave finished work sitting unpushed locally.
- **Clean up merged worktrees promptly:** right after merging a worktree branch to `main` and pushing, remove the worktree (`orca worktree rm --worktree "id:..." --delete-branch` or `wt rm <task>`) so Rust `target/` and build caches do not pile up across worktrees. Run `wb-clean --dry-run` / `wb-clean --prune-worktrees` when disk usage is high.

## Vault, status & memory (`~/vault`)

- Starting on a project/topic: run `vault-recall <topic>` first (one read-only call, < 8 KB). Use `wb-status` for overall workbench health.
- After milestones: append terse `- ` bullets (no em dashes) with `vault-log "<Topic>" "<tags>"`. Never overwrite `Log/YYYY-MM-DD.md` directly. Run `vault-sync` to commit/push safely across offline/online travel.
- Keep `Projects/<Topic>.md` dated status line + `## Next session (start here)` block current, and `Open Threads.md` items `- [ ] text ([[YYYY-MM-DD]])`.
- Periodically check `memory-stale` to keep `MEMORY.md` lean and accurate.

## Writing in your voice

- Before drafting anything to send under your name (GitHub PR/issue comments, Discord, mod portal posts, forums, email), read `~/vault/Projects/Voice Profile.md` (`wbconf get voice_profile`). Present drafts paste-ready in a plain fenced code block (no `>` markers, no lead-in line inside it). Show drafts; never post without an explicit yes.
- When you edit a draft or say it sounds off, append a dated line (`YYYY-MM-DD | the draft said | you wanted | lesson`) to the profile's `## Corrections log`. Never put secrets or personal data of others in the profile.
