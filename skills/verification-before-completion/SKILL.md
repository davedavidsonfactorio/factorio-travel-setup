---
name: verification-before-completion
description: Use before claiming any task is complete, fixed, passing, or ready for review—requires running fresh verification commands and observing real output first.
---

# Verification Before Completion

**Evidence before assertions, always.**

Before saying "done", "fixed", or "passes":
1. Identify the exact verification command(s) for what changed (unit tests, headless Factorio run, linter, `./install.sh check`).
2. Run `wb-test --slice --json` **fresh after your final edit** before claiming completion, or `wb-test --full --json` **fresh after your final edit** for milestone and release gates (never rely on a pre-edit run), and require exit code `0`, a non-null `"receipt"` path, and an integer `"run_seq"` in that invocation's own JSON output (dirty, filtered, or unrestricted plugin-autoload runs return `"receipt": null` and never satisfy fresh certification). Run any additional checks identified above. An initially clean gated run fails closed if HEAD, the worktree, or the test environment changes during execution; only an undisturbed clean run mints a receipt.
3. Read the actual exit code and output (watch for skipped tests, warnings, or silent errors).
4. Report the exact command run and observed result faithfully—including anything you could not verify locally.

Save the pre-merge OID before a clean `git merge --ff-only`. Coordinators can run `wb-test --verify-receipt --min-tier slice --base <pre_merge_oid>` (warm target under 100 ms on standard `< 500`-file repositories and bounded project venvs; up to 250 ms locally / 500 ms under `WB_CI_RELAXED_PERF=1` on multi-thousand-file inventories due to dual locked TOCTOU tree verification) to reuse evidence for identical tree bytes and environment. Slice coverage must include the current nonempty diff and start at or before that base. Omit `--base` when `origin/main` still identifies the integration base. An empty diff requires a full receipt. Require `wb-test --full --base <pre_merge_oid>` and `wb-test --verify-receipt --min-tier full --base <pre_merge_oid>` at full gates (omitting `--base` only when `origin/main` still identifies the pre-merge integration base). If verification fails, rerun the required tier. Code review and manifest checks still apply.
