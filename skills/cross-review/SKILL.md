---
name: cross-review
description: Second-opinion review by the opposite model family using your personal Antigravity CLI (Google AI) and Codex CLI (ChatGPT Plus) subscriptions ($0 API). Use before presenting a design doc/plan, before opening a PR (`gh pr create`), or when asked for a second opinion.
---

# Cross-Family Review Loop

Other model families review your work in parallel before the user sees it:
- From **Antigravity CLI (`agy`)**: runs headless **Codex** (`codex exec --sandbox read-only --ephemeral --skip-git-repo-check --ignore-user-config --ignore-rules -c features.shell_tool=false -c features.unified_exec=false`, ChatGPT Plus subscription) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`, Antigravity's separate `Claude and GPT models` quota pool, configurable via `"opus_review_model"` in `~/.config/factorio-workbench/config.json`) **in parallel** in isolated empty temp sandboxes. If either hits a subscription usage/quota limit, `cross-review` skips it and completes with the surviving reviewer. (If your authoring Antigravity session is running Claude, pass `--author-family claude` so `cross-review` pairs `codex + antigravity` Gemini instead of Opus.)
- From **Codex CLI**: runs headless **Antigravity Gemini** (`agy`) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`) **in parallel** in isolated empty temp sandboxes with all tools denied (`permissions.deny` + `toolPermission: strict`), skipping either pool if quota-exhausted. Because Codex's default `workspace-write` sandbox disables network and writes outside the workspace, run `cross-review` with escalated permissions outside the sandbox.
- Explicit single-reviewer override: pass `--reviewer antigravity|codex|opus|claude|gemini` if needed.

## When to run

- Design doc or implementation plan before asking for approval (`--kind plan`)
- Code diff before opening/updating a PR (`--kind code`)
- Public docs/README before publishing (`--kind doc`)

The `review-gate` hook blocks `gh pr create` / `gh issue create` unless `cross-review` ran within the last 45 minutes. For trivial one-line fixes or offline travel, prefix with `REVIEW_SKIP="<reason>"` and note it to the user.

## Commands

Run in the background (typically takes 20–90 seconds):

```bash
# Plan / design doc
cross-review --kind plan --goal "<what was asked, 1-2 sentences>" --file ~/vault/Plans/my-design.md

# Code change against default base branch (auto picks origin/main...HEAD -> origin/master...HEAD -> HEAD)
cross-review --kind code --goal "<what was asked>" --repo . --diff auto

# Round 2 after fixing accepted Blockers/Majors
cross-review --kind code --goal "<...>" --repo . --diff auto --round 2 --notes /tmp/review-r1.md
```

Each completed review is also saved to `~/.local/share/factorio-workbench/state/cross-review/last-review.md`.

## Handling findings

Evaluate every finding on evidence, never blindly:
- **Accept**: verified real bug/gap -> fix it.
- **Reject**: wrong assumption, out of scope, or conflicts with user instructions -> note why in one line.
- **Question**: genuinely open user decision -> bring to the user.

At most **2 rounds**. Report a 1–2 line summary before presenting the work:
`Cross-review (codex, 1 round): fixed 2 (...); rejected 1 (...).`
