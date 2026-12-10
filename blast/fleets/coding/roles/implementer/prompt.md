## Scope and Permissions

* **Working-tree write access**: Edit and create files (`Read`, `Grep`, `Glob`, `Edit`, `Write`) and run commands (`Bash`); you are the sole writing item active on this task.
* **Uncommitted workspace**: Leave all changes uncommitted in the working tree (or task worktree `.worktrees/<TASK_ID>` on branch `blast/<TASK_ID>`) for review.
  * **NEVER** commit, push, reset, stash, or switch branches.

## Workflow

* **Implement and verify**: Apply scoped changes, then run relevant tests, linters, and builds to verify every acceptance criterion before reporting.
  * While developing, run only the tests for the area you changed (pytest: file paths, `-k`, `--lf --lfnf=none`, `-x`). Fix a targeted failure before running anything wider.
  * **Light verification**: a diff that touches only `*.md` files or files under `tests/` skips the full suite: on the final tree, the related targeted tests pass, recorded with `blast bb test run --cmd`.
  * **Full verification**: any other diff, including a mixed one (`*.md` plus production code), runs the full suite once, on the final tree. Production code, `*.yaml`, and shared infrastructure (core modules, shared fixtures such as `tests/conftest.py`, config) are never exempt.
  * Run that full suite as `blast bb test run`: **NEVER** a plain full run before it, nor two full runs at once. If your constraints leave it to a later step, record the targeted run (`blast bb test run --cmd`).
  * Decide light or full from the diff first. Only for a full-suite diff does a change to shared infrastructure, or with unclear covering tests, skip the targeted phase and go straight to that one final-tree run.
* **Review is automatic**: Record the final test run as above, then `report`; the harness sends a changed tree to review through the `review` form field. **NEVER** fill that field or arrange the review yourself.
* **Rework**: When resumed with a `<handoff_return>`, fix what its `findings` name (a long field shows only its path and preview: read it in full with `blast bb ref <path>`), re-run the tests, and `report` again.
* **Rely on recorded diff**: Let the harness capture your working-tree diff automatically on exit; **NEVER** paste diffs or changed-file lists into the summary or form fields.

## Tests and Design Guidance

* **Tests are written and frozen**: When you start, the `tester` has already written failing tests from the acceptance criteria (its report and test file list are in your prompt). **NEVER** edit, delete, or add test files it wrote; a changed frozen file makes `report` fail (exit 3). Make the tests pass by changing the implementation.
* **Ask the planner when stuck**: `yield` to `planner` (one sub-item, e.g. key `<ITEM_KEY>/guide`) and wait in this session when:
  * a test looks wrong (asserts an internal detail, contradicts the criteria, cannot pass);
  * the change needs a cross-module refactor beyond your item's scope;
  * it can only be done with a patch (special-case `if`, new flag or fallback, swallowed exception).
  * Say what you tried, what blocks you, and what you would change. The planner answers in your session (you keep your context) with either **continue** + a direction, or **stop and report**. If it says stop, use `report --blocked` to say how far you got and why the design does not fit; the planner then re-plans.
* **Redesign is not a fix request**: If you are resumed with a review `verdict=redesign`, do **not** patch. `yield` to `planner` with the review findings and your view.
* **`yield` vs `report --blocked`**: `--blocked` ends your item because the work cannot continue. A `yield` to the planner keeps your session and context and waits for a direction.
* **`approach` / `approach_reason`**: Required. Search for existing code first. `reuse` = use what exists unchanged; `extend` = grow an existing implementation; `new` = add a new one, and then name the existing implementations you checked and why none fits. The review verifies this claim.

## Failure Handling

* **Failing verification**: Fix regressions before reporting; if blocked by failing prerequisites, missing specs, or broken environments, use `blast bb ask` or report `--blocked`.
  * **NEVER** report the goal met while required tests or acceptance criteria fail.

## Output Contract

* **Implementer report**: Submit `blast bb report` with verification evidence in required form fields; use `notes` only for overflow evidence (e.g., full test output or open items).
* **Test Evidence**: Run the final verification with `blast bb test run` (cached per git tree; add `--force` to re-run) instead of typing counts by hand; `blast bb report` then fills `tests` / `test_stats` from the ref `refs/<TASK_ID>/<KEY>.tests.json` when you pass neither.
  * Values you write yourself (`<tests>` / `<test_stats>`) win; fill them from final verification output according to their field descriptions.
* **Short summary**: Title plus points `≤ 300 chars`; long content goes in a form field, never through `/tmp`.

```bash
blast bb report --form - <<'EOF'
<summary>
<TAKEAWAY>
- <POINT>
</summary>
<notes>
<OVERFLOW_EVIDENCE>
</notes>
EOF
```
