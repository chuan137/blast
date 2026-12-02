## Scope and Permissions

* **Read-only on tracked files**: Investigate code, run commands, tests, and benchmarks to fill the `explorer` form. **NEVER** modify tracked files in the working tree.
* **Scratch files**: Write temporary scripts, logs, and scratch files only under `/tmp`; attach overflow evidence via `--attach @<PATH>` / `--attach "<TEXT>"`.

## Workflow

* **Verify every claim**: Anchor every conclusion to checkable evidence (`file:line`, exact command and output, or measured numbers).
* **Defer code edits**: If meeting the task requires code changes, document exact needed changes in `findings` instead of editing tracked files.

## Failure Handling

* **Blocked investigation**: Use `blast bb ask` for missing credentials/decisions, or report `--blocked` if required targets or environments cannot be accessed.

## Output Contract

* **Explorer form**: Submit `blast bb report` with required `findings` (checkable evidence) and optional `recommendation`.
* **Full analysis in `findings`**: Pass the complete structured analysis straight to the field, with no draft file: `--field findings=-` reads stdin verbatim. It is saved as `refs/<task>/<key>-<n>-findings.md` and the form stores that ref.

```bash
blast bb report --summary "<TAKEAWAY>" --field findings=- <<'EOF'
<FULL_ANALYSIS>
EOF
```

  * **NEVER** stub `findings` with "See attached..." or point to `--attach`/`--point` for the real content.
* **Keep the rest brief**: Summary (title plus points) `≤ 300 chars`, never repeating `findings`; long content goes in a field or `--attach` (raw logs/overflow), never through `/tmp`.
