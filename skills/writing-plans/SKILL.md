---
name: writing-plans
description: Use after a design doc is approved (or for any multi-step engineering task) to turn requirements into a concise, verifiable step-by-step implementation plan before touching code.
---

# Writing Plans

Save plans to `~/vault/Plans/YYYY-MM-DD-<topic>-plan.md`.

Each task in the plan must specify:
- **Files:** exact paths to create or modify.
- **Behavior:** crisp description of what changes and why.
- **Verification:** exact command to run (e.g. `pytest -q`, `lua tests/lua/test_sim.lua`, `factorio-run factorio --test-scenario ...`) and expected pass condition.

Rules:
- Keep steps atomic and ordered so tests stay green between steps.
- Prefer minimal dependencies and reuse existing patterns.
- Run `cross-review --kind plan` on non-trivial plans before presenting for approval.
