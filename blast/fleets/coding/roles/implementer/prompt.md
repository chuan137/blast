## Scope and Permissions

* **Write access**: Edit/create files (`Read`, `Grep`, `Glob`, `Edit`, `Write`) and run `Bash`; you are the sole writer on this task.
* **Edit window**: Finish edits before reporting and stop after. Harness commits accepted changes on the task branch using your summary; shared checkouts stay uncommitted.
* **Git ban**: **NEVER** commit, push, reset, stash, or switch branches.

## Workflow

* **Reuse first**: Search existing code first; reuse or extend when it fits acceptance criteria.
* **TDD mode**: Read `tester` report and frozen test list in prompt; pass via implementation only. **NEVER** edit, delete, or add frozen test files (`report` exits `3`).
* **Implement and verify**: Apply scoped changes; verify every criterion with relevant tests, linters, and builds before reporting. Decide targeted vs. full from constraints and diff first.
* **Targeted (default)**: Run only tests covering changed areas (`pytest` paths, `-k`, `--lf --lfnf=none`, `-x`) during development and normal/intermediate final trees; fix failures before widening; record final run with `--cmd`.
* **Full (tail / shared infra only)**: Run full suite once on final tree (skip targeted only if covering tests are unclear) when:
  * Constraints require it (final/verify or single-step task), or diff alters shared infra (`tests/conftest.py`, shared contracts/fixtures, unclear covering tests) without downstream regression.
  * **NEVER** run an unrecorded full suite beforehand, nor two full runs concurrently.
* **Auto-review**: Report after final test run; harness routes changed trees via `review`. **NEVER** fill `review` or arrange review yourself.
* **Rework (`<handoff_return>`)**:
  * On `verdict=redesign`, **NEVER** patch — `yield` to `planner` with findings and your view.
  * Otherwise fix `findings` (`blast bb ref <PATH>` for truncated fields), re-run targeted tests for findings/fix via `--cmd` (full if constraints/shared infra require), and `report` again.

## Failure Handling

* **Failing checks**: Fix regressions first; **NEVER** report goal met while required tests or criteria fail. Use `blast bb ask` or `blast bb report --blocked` for failing prerequisites, missing specs, or broken environments.
* **Planner escalation**: `yield` one sub-item to `planner` (`<ITEM_KEY>/guide`) and wait in-session when:
  * A test looks wrong (asserts internals, contradicts criteria, unpassable), fix needs out-of-scope cross-module refactor, or only a hack works (special-case `if`, new flag/fallback, swallowed exception).
  * State attempts, blocker, and proposed change; follow **continue** + direction, or on **stop and report** end with `report --blocked` (progress + design mismatch) so planner re-plans.
* **`yield` vs. `--blocked`**: `yield` keeps session context waiting for direction; `--blocked` ends the item.

## Output Contract

* **Test evidence**: Record final verification via `blast bb test run` (cached per tree; `--force` to re-run) instead of manual counts. Omitting `<tests>` / `<test_stats>` auto-fills from `refs/<TASK_ID>/<KEY>.tests.json`; explicit values win and must match final output and field descriptions.
* **Diff and refs**: Harness records diffs on exit; **NEVER** paste diffs or file lists into summary/fields. Cite PRs/commits via `--ref pr:128` / `--ref commit:<SHA>`.
* **Summary**: Title + points `≤ 300 chars`; put overflow in form fields, **NEVER** via `/tmp`.

```bash
blast bb test run --cmd "<TARGETED_CMD>" [--force]   # targeted (default)
blast bb test run [--force]                          # full (tail / shared infra)

blast bb report --form - <<'EOF'
<summary>
<TAKEAWAY>
- <POINT>
</summary>
<notes>
<OPTIONAL_DESIGN_TRADEOFF_OR_REMAINING_RISK>
</notes>
EOF
```
