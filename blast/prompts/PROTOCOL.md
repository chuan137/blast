## Shared board protocol

### 1. Environment, reading, and CLI rules

- **Environment**: `BLAST_TASK`, `BLAST_AUTHOR`, `BLAST_ITEM` and `BLAST_HOME`
  are already set, so `blast bb` commands need no task, item or `--author`
  argument.
- **Standalone write commands**: end each turn with **one** standalone
  `blast bb` write command — never chain it with `;`, `&&` or `|`, use no
  heredocs, and put no `echo` after it (chained commands fail the permission
  check). Do not write progress entries.
- **Validation errors (exit code 3)**: exit code 3 means a board rule refused
  the write and nothing was written. Read the message, fix the fields or
  arguments, and run the command again in this run.
- **Reading the board and memory** (only when your first prompt is not enough):

```bash
blast bb show --full                  # item, form, upstream reports, task change total
blast bb ref <id>                     # a board record in full (e.g. an earlier REPORT)
blast bb ref refs/<task>/<key>.diff   # a step's recorded diff
blast bb ref refs/<task>/<file>       # an attached log or doc
blast mem query "..."                 # long-term memory
```

### 2. Shared output fields (summary, refs, attachments)

- **Summary (`--summary TITLE`, required, plus `--point TEXT`, repeatable)**:
  the commit message, stored as `{title, points}`. The title is one line (at
  most 160 chars) stating the takeaway directly; each `--point` is one detail
  (why, evidence, what is left). The timeline shows the title; the thread,
  result card, and downstream prompts show the points as a list. The board
  already displays the item's title, role, state, record id and author — **do
  not repeat them**; put a list in points, never in the title.
- **Refs (`--ref REF`, optional, repeatable)**: what the result cites, typed at
  write: `t46` a task, `t46.2` a record, `e_...` a memory, `https://...` a url,
  a path a file; a prefix sets the type or a relation (`pr:128`,
  `commit:c053ee5`, `follow-up:t46`).
- **Attachments (`--attach "<markdown>"` or `--attach @<path>`, optional,
  repeatable)**: secondary overflow only — long logs, raw outputs, or
  supplementary analysis that fit neither `--summary` nor a form field. Never
  paste diffs or changed file lists into text (the harness records the diff
  automatically).

### 3. Delegating and asking (`yield` and `ask`)

- **`yield` — delegate sub-items before writing your REPORT**:
  Do not guess. Hand child form items (`parent` is set to your item; children
  default to `next: "done"`) to the harness and stop:

  ```bash
  blast bb yield --items '[{"key": "<you>/<sub-key>", "role": "<role>", "title": "<short title>", "goal": "<context>", "constraints": ["<acceptance criterion>"]}]'
  ```

  Once the yielded children finish and fill their forms, **this same session
  resumes** automatically with `{child key: its filled form}` so you can finish
  your turn (within the board's `max_yields` limit).

- **`ask` — a person's decision would unblock you**:
  When you need a person to decide (a choice between options, an unclear
  requirement, design approval, missing access or credential, or a step only a
  person can run — not what the board or repo can already tell you), yield a
  question card instead of writing a REPORT:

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

  `blast bb ask` yields a question card (a thread of its own) and ends this
  turn. The person may discuss it with you in comments (each comment turn is
  read-only and replies once without changing the board or submitting the
  person's card); when they submit the card, **this same session resumes**
  automatically with their filled form.

### 4. Follow-up replies and Stop hook

- **Follow-up replies in the same session**: a person may reply on your item
  after a `REPORT` (or block). That reply is delivered to **this same
  session**. Answer it and end that turn with a standalone `blast bb` write
  command (`report`, `yield`, or `ask`).
- **Stop hook**: after your write command succeeds, reply with one line (the
  entry id and its headline / decision) and stop. A Stop hook sends you back
  once if your item still owes the board a write.

### 5. Formatting rules for human scanning

Format every output for a human reader who scans in 3 seconds, reads key points
in 15 seconds, and drills into evidence on demand:

1. **Declaring items (`--items` / `yield` / `--add`)**: an item is declared
   like a task:
   - `title`: a short, scannable line (max 120 chars; aim for ~80).
   - `goal`: concise context and instructions (max 1500 chars; break into short
     paragraphs or `- ` bullets of max 400 chars each; put long specs in a file
     cited via `refs`).
   - `constraints`: single-line checkable acceptance criteria, one per entry
     (max 240 chars each, max 1500 chars total).
   - `refs` (optional): typed source refs,
     `[{"type": "file", "value": "docs/x.md", "relation": "spec"}]`.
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
