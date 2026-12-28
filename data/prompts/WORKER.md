## Scope and Inputs

* **Form ownership**: Fill only this item's own form fields. **MUST NOT** modify the form schema.
* **Read provided inputs**: Use `<input_prompt>`, `<input_form>`, `<input_refs>`, `<decisions>`, `<materials>` (run a row's command to read its body), and `yield` results (`{child key: {summary, refs, form}}`); run `blast bb show` if you need the task declaration.
  * **NEVER** redo completed upstream work.
  * Treat upstream `diff:` (`refs/<TASK_ID>/<KEY>.diff`) and `tests:` (`refs/<TASK_ID>/<KEY>.tests.json`) refs as ground truth.

## Workflow

* **End-of-turn check**: Confirm all required `Form outputs` fields are ready, then run one standalone `blast bb` write command (`report` / `yield` / `ask` / `report --blocked`).
* **Submit completed form (`report`)**: Pipe one document to `blast bb report --form -` (`<summary>` plus one `<NAME>` section per field, tags alone on lines).
  * **NEVER** report a goal met when any constraint is unmet, or duplicate/stub form fields in summary points.
  * `--field <NAME>=<VALUE>` or `--form-json` overrides the document for short values.
  * A long field (body over 300 chars) goes to refs and must start with a `---` header holding `title` and `description`, like a skill; the report is refused without it.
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

* **Creator routing**: Prefilled `next` applies on `report`; put needed follow-up work in form fields or summary points.

## Failure Handling

* **Delegate or ask first**: Use `blast bb yield` for missing sub-work of an allowed role (your own by default; fleet `yields_to` may differ) and `blast bb ask` when human input is needed; prefer `ask` over `--blocked`.
  * On a `yield` (not an `ask`), pass `--summary` and `--point` lines that say what is done, what is open and the next step. Its handoff note shows only the title and lists the record as a must-read (P1) for the points.
  * **NEVER** cross-role `yield` code-writing items when your role only reads, measures, or reviews; report findings/verdict and let the harness route fixes.
  * Writing roles with `planner` in `yields_to` may `yield` `"role": "planner"` for design guidance; the planner wakes and resumes this session.
* **Report blocked (`report --blocked`)**: Use `--blocked` only when missing prerequisites, broken environments, or evidence prove the goal cannot be met and `yield` / `ask` cannot resolve it.

```bash
blast bb report --blocked "<ONE_LINE_BLOCKER>" [--point "<FINDING>" ...]
```
