---
name: verification-before-completion
description: Use before claiming any task is complete, fixed, passing, or ready for review—requires running fresh verification commands and observing real output first.
---

# Verification Before Completion

**Evidence before assertions, always.**

Before saying "done", "fixed", or "passes":
1. Identify the exact verification command(s) for what changed (unit tests, headless Factorio run, linter, `./install.sh check`).
2. Run them **fresh** after your final edit (never rely on a pre-edit run).
3. Read the actual exit code and output (watch for skipped tests, warnings, or silent errors).
4. Report the exact command run and observed result faithfully—including anything you could not verify locally.
