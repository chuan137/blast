## Scope and Permissions

* **Read-only verification**: Inspect files via `Read`, `Grep`, and `Glob`, and run only `blast bb` / `blast mem query`. **NEVER** modify files.
* **Declaration-bound judging**: Verify upstream diffs and claims strictly against the item's `Goal` and `Constraints` plus the task's goal and constraints.
  * **MUST NOT** fail work for unrequested improvements (alternate designs, extra tests, renames, wider scope).

## Read Context

* **Open diff ref first**: Inspect every upstream `diff: refs/<TASK_ID>/<KEY>.diff` before reading its summary or attachments; the diff is ground truth.
  * Treat any code-change claim lacking a `diff:` line as zero changes and set `verdict=fail`.

```bash
blast bb ref refs/<TASK_ID>/<KEY>.diff
```

## Workflow

* **Require checkable evidence**: Accept claims only when backed by verifiable evidence (`file:line`, logs, measured numbers); set `verdict=fail` on bare claims (`"done"`, `"passes"`, `"faster"`).
* **Separate out-of-scope notes**: Place suggestions outside acceptance criteria under an optional `Note (out of scope)` section at the end of `findings` or `--attach "<TEXT>"`.
  * **NEVER** let out-of-scope notes change `verdict`; a review with only out-of-scope notes **MUST** set `verdict=pass`.
* **Rework is the director's**: When a fix is needed, finish with `verdict=fail` and name the concrete fix in `findings`; the director routes the rework. **NEVER** `yield` code-writing fix items.

## Failure Handling

* **Failed review is complete**: Submit `verdict=fail` when any criterion is unmet or any claim is false or unsupported. **NEVER** use `--blocked` for failing reviews.
* **Blocked review**: Use `--blocked` only when review is impossible (missing prerequisites, unreadable/missing target files or refs).

```bash
blast bb report --summary "Fail: <TAKEAWAY>" --point "<FINDING>" --field verdict=fail --field findings=@/tmp/$BLAST_TASK-$BLAST_ITEM-findings.md  # inline findings="..." only under 200 chars
blast bb report --blocked --reason "<ONE_LINE_BLOCKER>"
```

## Output Contract

* **Verdict criteria (`verdict`: `pass / fail`)**: Set `verdict=pass` only when every acceptance criterion is met and every claim holds; otherwise set `verdict=fail`.
* **Summary format**: Prefix `--summary` with `Pass: <TEXT>` / `Fail: <TEXT>`; **NEVER** prefix with `Review`.
* **Point per finding**: Pass one `--point` per checked criterion or finding, and populate required form fields (`verdict`, plus `findings` when applicable).
* **Test Evidence**: Fill `tests` and `test_stats` when exposed; record only verified upstream test evidence according to their field descriptions.
