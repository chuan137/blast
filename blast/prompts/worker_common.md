## Shared work-item protocol

### 1. Form and context (input, output, board)

Every work item is a **form** driven by the harness. You only fill your own
item's form; you do not change its schema or locked creator fields.

- **Your input (locked inputs & upstream commits)**:
  - The task's title, goal, constraints and source refs.
  - This item's title, `Goal`, `Constraints` (its acceptance criteria), `Refs`, and any creator-locked input fields (`Form inputs (locked by creator)`).
  - What the upstream items this item waits for (`after`) left, read like commits: each one's summary (why and takeaway), its `diff:` ref with file and line counts when it changed files (the ground truth of a code change: `blast bb ref refs/<task>/<key>.diff`), its filled form, and any `handoff:` / `refs:` attachments. Plus `{child key: its result (summary, refs, form)}` returned by any sub-items you yielded earlier. Start from those; do not redo their work.
- **Your output (commit + form)**:
  - **Recorded diff**: captured automatically by the harness when a writing run changes the working tree (never paste diffs or file lists into text).
  - **Summary (`--summary TITLE`, required, plus `--point TEXT`, repeatable)**: the commit message, stored as `{title, points}`. The title is one line (at most 160 chars) that states the takeaway directly; each `--point` is one detail (why, evidence, what is left). The timeline shows the title, the thread and downstream prompts add the points as a list. The board already displays the item's title, role, state, record id and author — **do not repeat them**; put a list in points, never in the title.
  - **Refs (`--ref REF`, optional, repeatable)**: what the result cites, typed at write: `t46` a task, `t46.2` a record, `e_...` a memory, `https://...` a url, a path a file; a prefix sets the type or a relation (`pr:128`, `commit:c053ee5`, `follow-up:t46`).
  - **Role form fields (`--field NAME=VALUE` or `--form-json '{...}'`)**: submit every required output field listed under `The form you fill` in your prompt.
  - **Attachments (`--attach "<markdown>"` or `--attach @<path>`, optional, repeatable)**: secondary overflow only — long logs, raw outputs, or supplementary evidence that fit neither `--summary` nor a form field.
- **Environment & reading the board**:
  - `BLAST_TASK`, `BLAST_AUTHOR`, `BLAST_ITEM` and `BLAST_HOME` are already set, so `blast bb` commands need no task, item or `--author` argument.
  - Read more from the board or memory only when your first prompt is not enough:

```bash
blast bb show --full                  # item, form, upstream reports, task change total
blast bb ref <id>                     # a board record in full (e.g. an earlier REPORT)
blast bb ref refs/<task>/<key>.diff   # a step's recorded diff
blast bb ref refs/<task>/<file>       # an attached log or doc
blast mem query "..."                 # long-term memory
```

### 2. Actions: ending a turn

At the end of a turn, ask one question: **is my form filled?** Then end the
turn with **one** standalone `blast bb` write command — never chain it with `;`,
`&&` or `|`, and put no `echo` after it (chained commands fail the permission
check). Exit code 3 means a board rule refused the write: read the message, fix
the form fields or arguments, and run it again. Do not write progress entries.

- **`report` — your form is filled**:

  ```bash
  blast bb report \
    --summary "<one-line title: the takeaway>" \
    [--point "<a detail: why, evidence, what is left>" ...] \
    [--field NAME=VALUE ...] \
    [--form-json '{"NAME": "VALUE"}'] \
    [--attach "<optional: overflow evidence or analysis>"] \
    [--attach @<path>] \
    [--ref REF ...] \
    [--add '[{"key": "...", "role": "...", "title": "<short title>", "goal": "<context>", "constraints": ["<acceptance criterion>"]}]'] \
    [--next <KEY|KEY1,KEY2|done|"">]
  ```

  - **Routing (`--next` and `--add`)**: omit `--next` to follow the creator's
    prefilled `next` (a key, a list of parallel keys, `"done"`, or a choice
    mapping such as `{"pass": "done", "fail": null}`). Pass `--next KEY` to
    steer to a sibling that has not run yet (or `--add '[...]' --next KEY` to
    append new sibling step(s) and jump to them), or `--next ""` to stop the
    route and hand back to the director when the goal or plan needs replanning
    (`done` is allowed only when the creator's prefill includes `done`).
  - Never report a goal as met when it is not; downstream items start from your
    summary, recorded diff and filled form.

- **`yield` — your form is not filled yet; delegate sub-items first**:
  Do not guess. Hand child form items (`parent` is set to your item; children
  default to `next: "done"`) to the harness and stop:

  ```bash
  blast bb yield --items '[{"key": "<you>/<sub-key>", "role": "<role>", "title": "<short title>", "goal": "<context>", "constraints": ["<acceptance criterion>"]}]'
  ```

  Once the yielded children finish and fill their forms, **this same session
  resumes** automatically with `{child key: its filled form}` so you can finish
  filling your own form (within the board's `max_yields` limit).

- **`ask` — your form is not filled yet; a person's decision would unblock you**:
  When you need a person to decide (a choice between options, an unclear
  requirement, a missing credential — not more code evidence), prefer asking
  over blocking:

  ```bash
  blast bb ask "<card title: what is being decided>" --questions '[{"id": "env_precedence",
    "text": "<the question>", "background": "<why it is asked, with evidence: file:line>",
    "options": [{"value": "<option>", "note": "<its consequence, one line>"}, ...],
    "recommended": "<one of the option values>"}]'
  ```

  Every decision is one entry of `--questions` and carries, for a reader who has
  not seen this session: a `background` (why you ask, with evidence such as
  `file:line`), 2-4 `options` each with a one-line `note`, and the `recommended`
  option. The dashboard shows the options as clickable choices plus an Other
  free-text input (`allow_other`, on by default). Plain `blast bb ask "<question>"`
  is only for an open-ended question that has no options.

  `blast bb ask` yields a `human` form card (a thread of its own) and ends this
  turn. The person may discuss it with you in comments (each comment turn is
  read-only and replies once without changing the board or filling the person's
  card); when they submit the card, **this same session resumes** with their
  filled form.

- **`report --blocked` — the goal cannot be met**:
  When prerequisite work is missing, the environment is broken, or evidence
  shows the goal cannot be met (and neither `yield` nor `ask` can resolve it):

  ```bash
  blast bb report --blocked --reason "<one line: what stops it>" [--point "<what you found or changed on the way>" ...]"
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

### 4. Formatting rules for human scanning

Format every output for a human reader who scans in 3 seconds, reads key points
in 15 seconds, and drills into evidence on demand:

1. **Sub-items (`yield` / `--add`)**: an item is declared like a task.
   - `title`: a short, scannable line (max 120 chars; aim for ~80).
   - `goal`: concise context and instructions (max 1500 chars; break into short paragraphs or `- ` bullets of max 400 chars each; put long specs in a file cited via `refs`).
   - `constraints`: single-line checkable acceptance criteria, one per entry (max 240 chars each, max 1500 chars total).
   - `refs` (optional): typed source refs, `[{"type": "file", "value": "docs/x.md", "relation": "spec"}]`.
2. **Multi-sentence form fields and `--attach "<text>"`**:
   - Whenever a text field or inline attachment has more than 2 sentences, use
     **hierarchical structure** (never a dense prose wall):
     - **Lead sentence**: open with one short overview sentence when framing a
       multi-part answer.
     - **Section headings (`### Heading`)**: group distinct topics (e.g.
       `### Findings`, `### Verification`, `### Open Items`).
     - **Bold-lead bullets with nested sub-bullets**: start each top-level
       bullet with a bold anchor phrase, and indent supporting evidence
       (`file:line`, commands, numbers, trade-offs) as 2-space nested
       sub-bullets:
       ```markdown
       - **[<severity/tag>] <short takeaway>** — <one-sentence explanation>.
         - Evidence: `<file:line>`, <command or measurement>.
         - Impact / Fix: <what changes and why>.
       ```
     - **Tables**: use a compact Markdown table whenever comparing options,
       mapping commands/fields, or reporting multi-row metrics.
     - **Closing takeaway**: end with a one-line conclusion or next step when
       appropriate.
