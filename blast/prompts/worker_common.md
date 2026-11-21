## Shared work-item protocol

### 1. Input and output are a form

Every work item is a **form** driven by the harness. You only fill your own
item's form; you do not change its schema.

- **Your input (locked inputs & upstream forms)**:
  - The task's target and constraints.
  - This item's `Goal` and any creator-locked input fields (`Form inputs (locked by creator)`, such as `files` or `topic`).
  - The reports, handoffs and filled forms of the upstream items this item waits for (`after`), plus `{child key: filled form}` returned by any sub-items you yielded earlier. Start from those upstream forms; do not redo their work.
- **Your output (the form you fill)**:
  - The output fields listed under `The form you fill` in your prompt (`summary` via `--summary`, plus your role's fields via `--field NAME=VALUE` or `--form-json '{...}'`).
- **Environment & reading the board**:
  - `BLAST_TASK`, `BLAST_AUTHOR`, `BLAST_ITEM` and `BLAST_HOME` are already set, so `blast bb` commands need no task, item or `--author` argument.
  - Read more from the board or memory only when the first prompt is not enough:

```bash
blast bb show --full          # the item, its form and the reports it waits for
blast bb ref <id>             # a board record in full (e.g. an earlier REPORT)
blast bb ref refs/<file>      # an attached log or handoff doc
blast mem query "..."         # long-term memory
```

### 2. Actions: ending a turn

At the end of a turn, ask one question: **is my form filled?** Then end the
turn with **one** standalone `blast bb` write command — never chain it with `;`,
`&&` or `|`, and put no `echo` after it (chained commands fail the permission
check). Exit code 3 means a board rule refused the write: read the message, fix
the form fields or arguments, and run it again. Do not write progress entries.

- **`report` — your form is filled**:
  Submit every required field of your form (plus optional `--handoff` or
  `--attach` for long evidence/logs):

  ```bash
  blast bb report \
    --summary "<plain recap in one or two sentences>" \
    [--field NAME=VALUE ...] \
    [--form-json '{"NAME": "VALUE"}'] \
    [--handoff "<longer evidence, logs, files involved, open items>"] \
    [--attach <path>] \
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
    filled form and handoff.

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

### 4. Summaries and handoffs

- **Summary** (`--summary`, required, at most 1500 chars): one or two plain
  sentences stating the outcome and which question or goal it settles. The board
  already displays the item's title, role, state, record id and author — **do
  not repeat them** in the summary.
- **Handoff** (`--handoff`): plain prose with minimal markdown styling — short
  paragraphs, flat `-` lists, inline `` `file:line` ``, and fenced code blocks
  only when quoting commands or output. No `#` title banner, metadata header
  (`Task:`, `Item:`, `Status:`), horizontal rules (`---`), tables, or bold
  labels on every bullet.
