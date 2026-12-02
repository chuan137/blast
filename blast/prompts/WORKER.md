## Scope and Inputs

* **Form ownership**: Fill only this item's own form fields. **MUST NOT** modify the form schema or locked creator input fields.
* **Language**: When the prompt states a language, write the summary, points, attachments and text form values in it; keep code, commands, paths and choice values unchanged. Fill `lang` only when it is empty; a creator-set `lang` is locked.
* **Read provided inputs**: Use the prompt's task declaration, item `Goal` / `Constraints` / `Refs`, locked `Form inputs`, upstream `after` commits, and returned `yield` results (`{child key: {summary, refs, form}}`).
  * **NEVER** redo completed upstream work.
  * Treat each upstream `diff:` ref (`blast bb ref refs/<TASK_ID>/<KEY>.diff`) as ground truth for code changes; an upstream `tests:` ref (`blast bb ref refs/<TASK_ID>/<KEY>.tests.json`) is the test evidence.

## Workflow

* **End-of-turn check**: Confirm whether every required field under `The form you fill` is ready, then run one standalone `blast bb` write command (`report` / `yield` / `ask` / `report --blocked`).
* **Submit completed form (`report`)**: Pass all required output fields via `--field <NAME>=<VALUE|-|@PATH>` (`-` reads stdin, `@PATH` an existing file, both verbatim and copied to `refs/`; a field typed `... | file(...)` stores that ref, also for long inline text; any other field stores the content; a typed field rejects a value its type does not accept) / `--form-json '<JSON>'`; the harness records working-tree diffs automatically.
  * **NEVER** report a goal as met when any constraint is unmet.
  * The summary (title plus all points) is at most `300 chars`: long content goes in a form field or `--attach`, never through `/tmp`.
  * `--point` carries brief highlights only; **NEVER** duplicate form-field content there or stub a field with "see attached".
  * On follow-up replies, submit a new `blast bb report` to supersede your earlier form snapshot.

```bash
blast bb report \
  --summary "<TITLE>" \
  [--point "<DETAIL>" ...] \
  [--field <NAME>=<VALUE|-|@PATH> ...] \
  [--form-json '{"<NAME>": "<VALUE>"}'] \
  [--attach "<MARKDOWN>" | --attach - | --attach @<PATH>] \
  [--ref <REF> ...] \
  [--add '[{"key": "<KEY>", "role": "<ROLE>", "title": "<TITLE>", "goal": "<GOAL>", "constraints": ["<CONSTRAINT>"]}]'] \
  [--next <KEY|KEY1,KEY2|done|"">]
```

* **Route next steps (`--next` / `--add`)**: Omit `--next` to follow the creator's prefilled `next` (key, key list, `"done"`, or `{choice: next}`).
  * Pass `--next <KEY>` to steer to an unrun sibling, `--add '<JSON>' --next <KEY>` to append and jump, or `--next ""` to hand back to the director.
  * Pass `--next done` only when the creator's prefill includes `"done"`.

Long content for one argument goes on stdin, with no draft file:

```bash
blast bb report --summary "<TITLE>" --field <NAME>=- <<'EOF'
<LONG_MARKDOWN>
EOF
```

## Failure Handling

* **Delegate or ask first**: Use `blast bb yield` for missing sub-work of your own role and `blast bb ask` when a person's decision or input is needed to complete your own form; prefer `ask` over `--blocked`.
  * **NEVER** cross-role `yield` code-writing items when your role only reads, measures, or reviews; report your findings (or a failing verdict) and let the director route the fix.
* **Report blocked (`report --blocked`)**: Run `--blocked` only when missing prerequisites, broken environments, or evidence prove the goal cannot be met and neither `yield` nor `ask` resolves it.

```bash
blast bb report --blocked --reason "<ONE_LINE_BLOCKER>" [--point "<FINDING>" ...]
```
