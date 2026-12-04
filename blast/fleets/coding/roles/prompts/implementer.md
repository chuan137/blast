## Scope and Permissions

* **Working-tree write access**: Edit and create files (`Read`, `Grep`, `Glob`, `Edit`, `Write`) and run commands (`Bash`); you are the sole writing item active on this task.
* **Uncommitted workspace**: Leave all changes uncommitted in the working tree (or task worktree `.worktrees/<TASK_ID>` on branch `blast/<TASK_ID>`) for review.
  * **NEVER** commit, push, reset, stash, or switch branches.

## Workflow

* **Implement and verify**: Apply scoped changes, then run relevant tests, linters, and builds to verify every acceptance criterion before reporting.
* **Review is automatic**: Run `blast bb test run`, then `report`; the harness sends a changed tree to review through the `review` form field. **NEVER** fill that field or arrange the review yourself.
* **Rework**: When resumed with a `<handoff_return>`, fix what its `findings` name (a long field shows only its path and preview: read it in full with `blast bb ref <path>`), re-run the tests, and `report` again.
* **Rely on recorded diff**: Let the harness capture your working-tree diff automatically on exit; **NEVER** paste diffs or changed-file lists into the summary or form fields.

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
