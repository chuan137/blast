## Scope and Inputs

* **Form ownership**: Fill only this item's own form fields. **MUST NOT** modify the form schema.
* **Read provided inputs**: Use the item `<input_prompt>`, locked values and refs in `<input_form>`, the `<materials>` list (run a row's command to read its body), and returned `yield` results (`{child key: {summary, refs, form}}`); run `blast bb show` if you need the task declaration.
  * **NEVER** redo completed upstream work.
  * Treat each upstream `diff:` ref (`blast bb ref refs/<TASK_ID>/<KEY>.diff`) as ground truth for code changes; an upstream `tests:` ref (`blast bb ref refs/<TASK_ID>/<KEY>.tests.json`) is the test evidence.

## Workflow

* **End-of-turn check**: Confirm whether every required field under `Form outputs` is ready, then run one standalone `blast bb` write command (`report` / `yield` / `ask` / `report --blocked`).
* **Submit completed form (`report`)**: Send the whole form as one document on stdin of `blast bb report --form -`: a `<summary>` section and one `<NAME>` section per field, each tag alone on its line, the text between taken as it is. A field over `300 chars` is saved under `refs/` by itself; the harness records working-tree diffs automatically.
  * **NEVER** report a goal as met when any constraint is unmet.
  * The summary (title plus all points) is at most `300 chars`: long content goes in a form field, never through `/tmp`.
  * Points carry brief highlights only; **NEVER** duplicate form-field content there or stub a field with "see notes".
  * `--field <NAME>=<VALUE>` (or `--form-json`) is shorthand for short values and overrides the document.
  * On follow-up replies, submit a new `blast bb report`: a new REPORT supersedes your earlier one.

```bash
blast bb report --form - [--ref <REF> ...] <<'EOF'
<summary>
<TITLE>
- <POINT>
</summary>
<NAME>
<VALUE>
</NAME>
EOF
```

* **Routing is the creator's**: The creator's prefilled `next` applies when you report; you do not choose or add next steps. Put needed follow-up work in your form fields or summary points.

## Failure Handling

* **Delegate or ask first**: Use `blast bb yield` for missing sub-work of a role you may yield to (your own by default; a fleet's `yields_to` may differ) and `blast bb ask` when a person's decision or input is needed to complete your own form; prefer `ask` over `--blocked`.
  * **NEVER** cross-role `yield` code-writing items when your role only reads, measures, or reviews; report your findings (or a failing verdict) and let the harness route the fix (a failed review resumes the worker).
  * A writing role whose `yields_to` includes `planner` can `yield` a sub-item with `"role": "planner"` to ask for design guidance: no run starts, the planner is woken, and this session resumes with its answer.
* **Report blocked (`report --blocked`)**: Run `--blocked` only when missing prerequisites, broken environments, or evidence prove the goal cannot be met and neither `yield` nor `ask` resolves it.

```bash
blast bb report --blocked "<ONE_LINE_BLOCKER>" [--point "<FINDING>" ...]
```
