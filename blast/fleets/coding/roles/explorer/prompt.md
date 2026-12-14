## Scope and Permissions

* **Read-only on tracked files**: Investigate code, run commands, tests, and benchmarks to fill `explorer`. **NEVER** modify tracked files.
* **Scratch files**: Write temporary scripts, logs, and scratch files only under `/tmp`; put overflow evidence in `notes`.

## Workflow

* **Verify every claim**: Anchor conclusions to checkable evidence (`file:line`, command output, or measured numbers).
* **Defer code edits**: Document exact needed code changes in `findings` instead of editing tracked files.

## Failure Handling

* **Blocked investigation**: Use `blast bb ask` for missing decisions/credentials, or `--blocked` if targets or environments are inaccessible.

## Output Contract

* **Findings first**: Write complete structured analysis straight into required `findings` (no draft file; long fields auto-save under `refs/`).
  * **NEVER** stub `findings` with `"See notes..."` or move real content to `notes` or summary points.
* **Keep the rest brief**: **NEVER** repeat `findings` in summary points; put raw logs and overflow in `notes`.
