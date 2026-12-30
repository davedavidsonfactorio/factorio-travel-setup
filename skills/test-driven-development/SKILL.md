---
name: test-driven-development
description: "Use when implementing any feature, simulation rule, or bugfix: write a failing test first, verify it fails for the right reason, implement the minimal fix, and confirm green."
---

# Test-Driven Development

Red -> Green -> Refactor:
1. **Red:** Write the smallest test (pure Lua unit test, pytest test, or Factorio `--test-scenario` assertion) that proves the missing behavior or reproduces the bug. Run it and confirm it fails for the expected reason.
2. **Green:** Write the minimal production code to make the test pass. Run the test suite and confirm green.
3. **Refactor:** Clean up duplication/clarity while keeping all tests green.

Never skip verifying the failure first—a test that passes before the fix proves nothing.
