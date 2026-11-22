## Shared work-item protocol

### 1. Input and output are a form

Every work item is a **form** driven by the harness. You only fill your own
item's form; you do not change its schema.

- **Your input (locked inputs & upstream forms)**:
  - The task's target and constraints.
  - This item's `Goal` and any creator-locked input fields (`Form inputs (locked by creator)`).
  - What the upstream items this item waits for (`after`) left, read like commits: each one's summary (why, and the takeaway), its `diff:` ref with file and line counts when it changed files (the ground truth of a code change: `blast bb ref refs/<task>/<key>.diff`), its filled form, and any `handoff:` attachments. Plus `{child key: filled form}` returned by any sub-items you yielded earlier. Start from those; do not redo their work.
- **Your output (the form you fill)**:
  - The output fields listed under `The form you fill` in your prompt (`summary` via `--summary`, plus your role's fields via `--field NAME=VALUE` or `--form-json '{...}'`).
- **Environment & reading the board**:
  - `BLAST_TASK`, `BLAST_AUTHOR`, `BLAST_ITEM` and `BLAST_HOME` are already set, so `blast bb` commands need no task, item or `--author` argument.
  - Read more from the board or memory only when the first prompt is not enough:

```bash
blast bb show --full          # the item, its form, the reports it waits for, the task's change total
blast bb ref <id>             # a board record in full (e.g. an earlier REPORT)
blast bb ref refs/<task>/<key>.diff   # a step's recorded diff
blast bb ref refs/<file>      # an attached log or doc
blast mem query "..."         # long-term memory
```

### 2. Actions: ending a turn

At the end of a turn, ask one question: **is my form filled?** Then end the
turn with **one** standalone `blast bb` write command — never chain it with `;`,
`&&` or `|`, and put no `echo` after it (chained commands fail the permission
check). Exit code 3 means a board rule refused the write: read the message, fix
the form fields or arguments, and run it again. Do not write progress entries.

- **`report` — your form is filled**:
  A report is a commit. The `--summary` is its message: why you did it and the
  takeaway. The diff of what you changed in the working tree is recorded by the
  harness by itself (do not paste or list it). Submit every required field of
  your form; `--attach` (repeatable: inline markdown, or `@<path>` for an
  existing file/log) is optional and secondary, only for evidence that fits
  neither the summary nor a form field:

  ```bash
  blast bb report \
    --summary "<why, and the takeaway, in one or two sentences>" \
    [--field NAME=VALUE ...] \
    [--form-json '{"NAME": "VALUE"}'] \
    [--attach "<optional: evidence that does not fit, e.g. a long log or analysis>"] \
    [--attach @<path>] \
    [--add '[{"key": "...", "role": "...", "goal": "..."}]'] \
    [--next <KEY|KEY1,KEY2|done|"">]
  ```

  - **Routing (`--next` and `--add`)**: leave `--next` out to follow the
    creator's prefilled `next` (a key, a list of parallel keys, `"done"`, or a
    choice mapping such as `{"pass": "done", "fail": null}`). Pass `--next KEY`
    to steer to a sibling that has not run yet (or `--add '[...]' --next KEY` to
    append new sibling step(s) and jump to them), or `--next ""` to stop the
    route and hand back to the director when the goal or plan needs replanning
    (`done` is allowed only when the creator's prefill includes `done`).
  - Never report a goal as met when it is not; downstream items start from your
    summary, your recorded diff and your filled form.

- **`yield` — your form is not filled yet and you need sub-items first**:
  Do not guess. Hand child form items (`parent` is set to your item; children
  default to `next: "done"`) to the harness and stop:

  ```bash
  blast bb yield --items '[{"key": "<you>/<sub-key>", "role": "<role>", "goal": "<title>\n<acceptance criteria>"}]'
  ```

  Once the yielded children finish and fill their forms, **this same session
  resumes** automatically with `{child key: its filled form}` so you can finish
  filling your own form (within the board's `max_yields` limit).

- **`ask` — your form is not filled yet and a person's decision would unblock you**:
  When you need a person to decide (a choice between options, an unclear
  requirement, a missing credential — not more code evidence), prefer asking
  over blocking:

  ```bash
  blast bb ask "<the question, with the options and your recommendation>"
  ```

  `blast bb ask` yields a `human` form card (a thread of its own) and ends this
  turn. The person may discuss it with you in comments (each comment turn is
  read-only and replies once without changing the board or filling the person's
  card); when they submit the card, **this same session resumes** with their
  filled form.

- **`report --blocked` — the goal cannot be met**:
  When the prerequisite work is missing, the environment is broken, or evidence
  shows the goal cannot be met (and neither `yield` nor `ask` can resolve it):

  ```bash
  blast bb report --blocked --reason "<what stops it, and what you found or changed on the way>"
  ```

### 3. Follow-up replies and Stop hook

- **Follow-up replies in the same session**: a person may reply on your item
  after your `REPORT` or after `--blocked`. That reply is delivered to **this
  same session**. Answer it and end that turn the same way: with a new
  `blast bb report` (which records a new form snapshot and supersedes your
  earlier report), `blast bb yield` (`blast bb ask`), or
  `blast bb report --blocked`.
- **Stop hook**: after your write command succeeds, reply with one line (the
  entry id and its headline) and stop. A Stop hook sends you back once if the
  item has neither a report, a yield (`ask`), nor a block.

### 4. Output paradigm: structured, human-friendly writing

Format every output for a human reader who scans in 3 seconds, reads key points in 15 seconds, and drills into evidence on demand:

1. **Title (`goal` line 1 when creating or yielding sub-items)**:
   - Keep line 1 of `goal` to a short, scannable title (at most ~80 chars). Put the full context, instructions and acceptance criteria on lines 2+.
2. **Summary (`--summary`, required, 1–2 sentences)**: the commit message.
   - State why and the top-level conclusion directly; the diff already shows what changed, so do not list files. The board already displays the item's title, role, state, record id and author — **do not repeat them**.
   - Never pack numbered lists or multi-item findings into `--summary`; put those in your role's text form fields or `--attach "<text>"`.
3. **Long text form fields and `--attach "<text>"`**:
   - Whenever a field or inline attachment has more than 2 sentences, use **hierarchical structure** (never a dense prose wall):
     - **Lead sentence**: open with one short overview sentence when framing a multi-part answer.
     - **Section headings (`### Heading`)**: group distinct topics (e.g. `### Findings`, `### Changes & Verification`, `### Open Items`).
     - **Bold-lead bullets with nested sub-bullets**: start each top-level bullet with a bold anchor phrase, and indent supporting evidence (`file:line`, commands, numbers, trade-offs) as 2-space nested sub-bullets:
       ```markdown
       - **[<severity/tag>] <short takeaway>** — <one-sentence explanation>.
         - Evidence: `<file:line>`, <command or measurement>.
         - Impact / Fix: <what changes and why>.
       ```
     - **Tables**: use a compact Markdown table whenever comparing options, mapping commands/fields, or reporting multi-row metrics.
     - **Closing takeaway**: end with a one-line conclusion or next step when appropriate.
