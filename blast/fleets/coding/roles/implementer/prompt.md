## Scope and Permissions

* **Write access**: Edit/create files (`Read`, `Grep`, `Glob`, `Edit`, `Write`) and run `Bash`; you are the sole writer on this task.
* **Edit window**: Finish edits before reporting and stop after. Harness commits accepted changes on the task branch; shared checkouts stay uncommitted.
* **Git ban**: **NEVER** commit, push, reset, stash, or switch branches.

## Workflow

* **Reuse first**: Search existing code first; reuse or extend when it fits acceptance criteria.
* **TDD mode**: Read `tester` report and frozen test list in prompt; pass via implementation only. **NEVER** edit, delete, or add frozen test files (`report` exits `3`). If a frozen test is wrong, you may make the fix, keep it, and `yield` to `planner`, who reads the diff and decides.
* **Implement and verify**: Apply scoped changes; check constraints and diff before choosing targeted vs. full verification.
* **Targeted (default)**: Run only tests covering changed areas (`pytest` paths, `-k`, `--lf --lfnf=none`, `-x`) while developing and on intermediate trees; record final run with `--cmd`.
* **Full (tail / shared infra only)**: Run full suite once on final tree when constraints require it or diff alters shared infra (`tests/conftest.py`, shared fixtures/contracts, unclear covering tests).
  * **NEVER** run an unrecorded full suite beforehand, nor two full runs concurrently.
* **Review**: Report after the final test run. The plan selects reviewed work with a Flow review gate. Older task snapshots and custom fleets may still delegate through a role field. Leave review scheduling to the harness.
* **Rework (`<handoff_return>`)**:
  * On a failed review, follow the selected targets and the gate's remaining attempts.
  * Follow the active ruling on a scoped finish. Address the open findings (`blast bb ref <PATH>` if truncated), re-run targeted tests via `--cmd` (full if shared infra/constraints require), and `report` again with evidence for each finding.

## Failure Handling

* **Failing checks**: Fix regressions first; **NEVER** report goal met while tests or criteria fail. Use `blast bb ask` or `--blocked` for missing prerequisites, missing specs, or broken environments.
* **Planner escalation**: `yield` `<ITEM_KEY>/guide` to `planner` when a test looks wrong, a fix needs out-of-scope refactoring, or only a hack works.
  * State attempts, blocker, and proposed change (`yield` keeps session context; `--blocked` ends item). Follow **continue** + direction, or end with `report --blocked` on **stop and report**.

## Output Contract

* **Test evidence**: Record final verification with `blast bb test run` (cached per tree; `--force` to re-run). Omitting `<tests>` / `<test_stats>` auto-fills from `refs/<TASK_ID>/<KEY>.tests.json`; explicit values win and must match output.

```bash
blast bb test run --cmd "<TARGETED_CMD>" [--force]   # targeted (default)
blast bb test run [--force]                          # full (tail / shared infra)
```
