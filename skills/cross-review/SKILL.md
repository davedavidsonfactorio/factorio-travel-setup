---
name: cross-review
description: Second-opinion review by the opposite model family using your personal Antigravity CLI (Google AI) and Codex CLI (ChatGPT Plus) subscriptions ($0 API). Use before presenting a design doc/plan, before opening a PR (`gh pr create`), or when asked for a second opinion.
---

# Cross-Family Review Loop

Another model family reviews your work before the user sees it:
- From **Antigravity CLI (`agy`)**: runs headless `codex exec --sandbox read-only --ephemeral --skip-git-repo-check --ignore-user-config --ignore-rules -c features.shell_tool=false -c features.unified_exec=false` in an empty temp dir, no user config/MCP servers, shell tools, or execpolicy rules (your personal ChatGPT Plus subscription).
- From **Codex CLI**: runs headless `agy --input-format stream-json --output-format stream-json --mode plan --sandbox --disable-slash-commands --settings '{"toolPermission":"strict"}'` in an empty temp dir (your personal Google AI subscription; every tool call is denied, the reviewer only reads the prompt). Because Codex's default `workspace-write` sandbox disables network and writes outside the workspace, run `cross-review` with escalated permissions outside the sandbox.
- Explicit override: pass `--reviewer antigravity|codex|claude|gemini` if needed.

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
