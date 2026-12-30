---
name: brainstorming
description: Use before building any non-trivial feature, tool, mod mechanic, or new project. Clarify intent, lay out concrete approaches with trade-offs, get approval on a written design doc before writing code.
---

# Brainstorming

For medium multi-step work with clear product architecture, combine the design and implementation plan in **one Design+Plan** document in `~/vault/Plans/`. Include files, behavior and verification steps. Run `cross-review --kind plan` once and present the combined document for one approval. Skip the separate design and plan rounds.

For work with unresolved product or architecture choices:
1. **Look first:** Inspect existing code, tests, and docs so you never ask what the codebase already answers.
2. **Clarify intent & constraints:** Ask focused questions (one message or one at a time, with concrete recommendations where sensible) until you know the why, goals, non-goals, and constraints.
3. **Lay out 2–3 real approaches:** Grounded in the codebase, with explicit trade-offs and a clear recommendation. Wait for the user to pick one.
4. **Write the design doc:** Save to `~/vault/Plans/YYYY-MM-DD-<topic>-design.md` (covering intent, goals/non-goals, constraints, approaches, user decisions vs. your calls, and what's left to the builder).
5. **Cross-review before presenting:** Run `cross-review --kind plan` on the design doc, fold in real fixes, then ask the user for approval.
6. **Hard gate:** Do not scaffold or write implementation code until the user approves the design (unless they explicitly ask for a throwaway spike or opt out).
