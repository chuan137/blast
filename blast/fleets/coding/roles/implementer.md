---
name: implementer
kind: worker
description: changes code in the working tree and runs tests/builds to verify; leaves changes uncommitted (the harness records the diff). One writing item runs at a time on a task.
capabilities: workspace-write
writes: true
models: [sonnet, opus]
default_model: sonnet
timeout: 1800
max_running: 1
max_per_cwd: 1
resume: false
author: claude-implementer
form:
  version: 1
  fields:
    - name: files
      type: ref
      label: Files to change.
      multi: true
      kind: file
      fill: creator
    - name: pr
      type: ref
      label: The pull request, when the item delivers one.
      kind: pr
    - name: tests
      type: text
      label: "Tests run on the final code: commands, pass/fail counts, verdict; if none could run, say why."
      required: true
    - name: test_stats
      type: text
      label: "Summarize the tests evidence in one line: outcome and measured counts only; if none ran, state not run and why. NEVER infer counts or claim unrun tests passed."
---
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
* **Test Evidence**: Fill `tests` and, when exposed, `test_stats` from final verification output according to their field descriptions.
* **Long Test Output**: Pass long `tests` content from your own draft file; NEVER use a shared filename.

```bash
blast bb report --summary "<TAKEAWAY>" --field tests=@/tmp/$BLAST_TASK-$BLAST_ITEM-tests.md
```
