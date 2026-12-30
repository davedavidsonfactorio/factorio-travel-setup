---
name: test-driven-development
description: "Use when implementing any feature, simulation rule, or bugfix: write a failing test first, verify it fails for the right reason, implement the minimal fix, and confirm green."
---

# Test-Driven Development

Red -> Green -> Refactor:
1. **Red:** Write the smallest test (pure Lua unit test, pytest test, or Factorio `--test-scenario` assertion) that proves the missing behavior or reproduces the bug. Run `wb-test --fast` or the single test and confirm it fails for the expected reason.
2. **Green:** Write the minimal production code to make the test pass. Repeat the same command and confirm green.
3. **Refactor:** Clean up duplication/clarity while keeping the inner loop green. Run `wb-test --slice` once the slice is green, on a clean commit for a reusable receipt.

Never skip verifying the failure first—a test that passes before the fix proves nothing.
