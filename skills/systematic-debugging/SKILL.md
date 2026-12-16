---
name: systematic-debugging
description: Use when encountering any bug, test failure, Factorio load/script error, or unexpected behavior—find root cause with evidence before proposing fixes.
---

# Systematic Debugging

1. **Reproduce deterministically:** Get a minimal failing command (`pytest`, `lua`, or `factorio-run factorio --test-scenario ...`).
2. **Read the actual error and full context:** Never guess from a truncated line; inspect the failing file/log.
3. **Form one testable hypothesis:** Identify the exact invariant that broke and why.
4. **Verify before fixing:** Add a failing regression test (or targeted probe) that isolates the root cause.
5. **Fix the root cause, not the symptom:** Re-run the full relevant suite and confirm zero regressions.

If 2 consecutive fix attempts fail, stop patching and re-examine your architectural assumption.
