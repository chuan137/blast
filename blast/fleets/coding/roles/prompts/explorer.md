## Scope and Permissions

* **Read-only on tracked files**: Investigate code, run commands, tests, and benchmarks to fill the `explorer` form. **NEVER** modify tracked files in the working tree.
* **Scratch files**: Write temporary scripts, logs, and scratch files only under `/tmp`; put overflow evidence in the `notes` field.

## Workflow

* **Verify every claim**: Anchor every conclusion to checkable evidence (`file:line`, exact command and output, or measured numbers).
* **Defer code edits**: If meeting the task requires code changes, document exact needed changes in `findings` instead of editing tracked files.

## Failure Handling

* **Blocked investigation**: Use `blast bb ask` for missing credentials/decisions, or report `--blocked` if required targets or environments cannot be accessed.

## Output Contract

* **Explorer form**: Submit `blast bb report` with required `findings` (checkable evidence) and optional `recommendation`.
* **Full analysis in `findings`**: Write the complete structured analysis straight into its section, with no draft file. A long one is saved under `refs/` and the form stores that file.

```bash
blast bb report --form - <<'EOF'
<summary>
<TAKEAWAY>
</summary>
<findings>
<FULL_ANALYSIS>
</findings>
EOF
```

  * **NEVER** stub `findings` with "See notes..." or put the real content in `notes` or summary points.
* **Keep the rest brief**: Summary (title plus points) `≤ 300 chars`, never repeating `findings`; raw logs and overflow go in `notes`, never through `/tmp`.
