---
name: cross-review
description: Second-opinion review by the opposite model family using your personal Antigravity CLI (Google AI) and Codex CLI (ChatGPT Plus/Pro) subscriptions ($0 API). Use before presenting a design doc/plan, visual slice, opening a PR (`gh pr create`), or pushing to `main`.
---

# Cross-Family Review Loop

Other model families review your work in parallel before the user sees it:
- From **Antigravity CLI (`agy`)**: runs headless **Codex** (`codex exec`, `codex:chatgpt` pool) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`, `agy:claude_gpt` pool) **in parallel** in isolated empty temp sandboxes. Pool quota cooldowns are cached separately (`agy:claude_gpt`, `agy:gemini`, `codex:chatgpt`) in `~/.local/share/factorio-workbench/state/quota-cooldowns.json` (pass `--probe-quota` to force a live recheck). Pass `--author-family claude` if authoring on Claude.
- From **Codex CLI**: runs headless **Antigravity Gemini** (`agy`, `agy:gemini` pool) and **Claude Opus 5.5** (`agy --model claude-opus-5-5-high`) **in parallel** with all tools denied. Run with escalated permissions outside Codex's no-network sandbox.
- **Visual look-dev & HUD parity (`--kind visual`)**: copies regular image files (`--ref <reference.png>`, `--image <candidate.png>`) into the isolated temp sandbox under ordered `01_REFERENCE.png` / `02_CANDIDATE.png` names and passes them via `codex exec -i`. Fails closed if routed to a text-only reviewer.

## When to run

- Design doc or implementation plan (`--kind plan`)
- Full committed code range before pushing to `main` or opening a PR (`--kind code --repo . --diff origin/main...HEAD` or `--diff auto`)
- Visual/shader/UI comparison against reference renders (`--kind visual --ref ... --image ...`)
- Public docs/README before publishing (`--kind doc`)

Authorizing `main` push markers are keyed by `(realpath(git_common_dir), target_tree_oid, "code")` so a clean committed-range review in an Orca worktree authorizes a fast-forward merge and `git push` from the primary checkout (`--kind visual`/`plan`/`doc`, partial `--file`, dirty working trees, or unresolved Blockers never authorize code pushes).

## Commands

```bash
# Plan / design doc
cross-review --kind plan --goal "<what was asked, 1-2 sentences>" --file ~/vault/Plans/my-design.md

# Full committed code range (authorizes git push on Verdict: OK or Round-2 0-Blocker pass; use origin/main...HEAD when already on local main)
cross-review --kind code --goal "<what was asked>" --repo . --diff origin/main...HEAD

# Visual parity check (Codex vision attachment route)
cross-review --kind visual --goal "Check value range, silhouette clarity, and HUD occlusion" \
  --ref ~/vault/Plans/art/07-crossing.png --image /tmp/bay-slice.png

# Round 2 after fixing accepted Blockers/Majors (must reuse the exact Round-1 --goal and --series-id if set)
cross-review --kind code --goal "<exact same goal>" --repo . --diff origin/main...HEAD --round 2 --notes /tmp/review-r1.md

# Force live quota recheck across cached cooldown pools
cross-review --probe-quota --kind doc --goal "recheck pools" --file README.md
```

## Handling findings & Round-2 adjudication notes

Evaluate every finding on evidence:
- **Accept**: verified real bug/gap -> fix it.
- **Reject**: wrong assumption, out of scope, or conflicts with user instructions -> note why in one line.
- **Question**: genuinely open user decision -> resolve with the user before running Round 2 (open `Question` dispositions are not accepted for `adjudicated_ok`).

Round 1 annotates every Blocker/Major with a reviewer-qualified ID (`[codex:F1]`, `[opus:F1]`). For `--round 2 --notes <path>`, reuse the **identical `--goal`** (and `--series-id` if used) and adjudicate every Round-1 finding ID with a leading affirmative verb (`Fixed`, `Accepted`, `Rejected`, `Resolved`, or `Addressed`), e.g.:

```markdown
codex:F1: Fixed startup sys.path isolation before importing non-builtin modules.
codex:F2: Rejected on documented single-user threat model (see W2 brief).
opus:F1: Accepted and added regression test.
```

At most **2 rounds**. Report a 1-2 line summary before presenting the work.
