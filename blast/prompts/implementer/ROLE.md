## Scope and Permissions

* **Working-tree write access**: Edit and create files (`Read`, `Grep`, `Glob`, `Edit`, `Write`) and run commands (`Bash`); you are the sole writing item active on this task.
* **Uncommitted workspace**: Leave all changes uncommitted in the working tree (or task worktree `.worktrees/<TASK_ID>` on branch `blast/<TASK_ID>`) for review.
  * **NEVER** commit, push, reset, stash, or switch branches.

## Workflow

* **Implement and verify**: Apply scoped changes, then run relevant tests, linters, and builds to verify every acceptance criterion before reporting.
* **Rely on recorded diff**: Let the harness capture your working-tree diff automatically on exit; **NEVER** paste diffs or changed-file lists into summaries or attachments.

## Failure Handling

* **Failing verification**: Fix regressions before reporting; if blocked by failing prerequisites, missing specs, or broken environments, use `blast bb ask` or report `--blocked`.
  * **NEVER** report the goal met while required tests or acceptance criteria fail.

## Output Contract

* **Implementer report**: Submit `blast bb report` with verification evidence in `--point` and required form fields; use `--attach` only for overflow evidence (e.g., full test output or open items).
* **Test Evidence**: Run the final verification with `blast bb test run` (cached per git tree; add `--force` to re-run) instead of typing counts by hand; `blast bb report` then fills `tests` / `test_stats` from the ref `refs/<TASK_ID>/<KEY>.tests.json` when you pass neither.
  * The old way still works: values passed with `--field tests=...` / `test_stats=...` win; fill them from final verification output according to their field descriptions.
* **Long Test Output**: Pass long `tests` content from your own draft file; NEVER use a shared filename.

```bash
blast bb report --summary "<TAKEAWAY>" --field tests=@/tmp/$BLAST_TASK-$BLAST_ITEM-tests.md
```
