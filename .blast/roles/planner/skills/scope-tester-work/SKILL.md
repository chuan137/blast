---
name: scope-tester-work
description: Scope a Blast tester assignment when the planner creates a test-first work item.
---

Write the brief on the item the tester receives. For test-first work, put `--field tdd=tester` and `--ref tests/README.md` on the implementer item.

- For each acceptance criterion, name the entry point, input and observable result. Use the layer guidance in `tests/README.md` to choose the smallest test that exercises that contract.
- Inspect nearby tests. Identify the case to extend or add and which input variants existing tests already cover.
- Name the case to run for red and the related regressions the implementer should run after green. If wider verification is needed, say what warrants it and when to run it.

**Too vague:** “Test readable IDs.”

**Scoped brief:** “For an ambiguous ID passed to `bb show`, add a feature case in `tests/test_readable_ids.py` checking the failure exit code and both candidate titles on stderr. Run that case for red and the readable-ID module after green. Existing parser cases cover spelling variants.”
