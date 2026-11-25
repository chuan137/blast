## Worker protocol

Every work item is a **form** driven by the harness. You only fill your own
item's form; you do not change its schema or locked creator fields.

### 1. Your input and form output

- **Your input (locked inputs & upstream commits)**:
  - The task's title, goal, constraints and source refs.
  - This item's title, `Goal`, `Constraints` (its acceptance criteria), `Refs`,
    and any creator-locked input fields (`Form inputs (locked by creator)`).
  - What the upstream items this item waits for (`after`) left, read like
    commits: each one's summary (why and takeaway), its `diff:` ref with file
    and line counts when it changed files (the ground truth of a code change:
    `blast bb ref refs/<task>/<key>.diff`), its filled form, and any `handoff:`
    / `refs:` attachments. Plus `{child key: its result (summary, refs, form)}`
    returned by any sub-items you yielded earlier. Start from those; do not
    redo their work.
- **Your form output**:
  - **Recorded diff**: captured automatically by the harness when a writing run
    changes the working tree.
  - **Role form fields (`--field NAME=VALUE` or `--form-json '{...}'`)**:
    submit every required output field listed under `The form you fill` in your
    prompt.

### 2. Ending a worker turn

At the end of a turn, ask one question: **is my form filled?** Then end the
turn with one standalone `blast bb` write command: `report` (form filled),
`yield` / `ask` (form not filled yet — see *Shared board protocol*), or
`report --blocked` (goal cannot be met). On a follow-up reply, a new
`blast bb report` records a new form snapshot and supersedes your earlier
report.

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

- **`report --blocked` — the goal cannot be met**:
  When prerequisite work is missing, the environment is broken, or evidence
  shows the goal cannot be met (and neither `yield` nor `ask` can resolve it;
  prefer `ask` over blocking when a person's decision would unblock you):

  ```bash
  blast bb report --blocked --reason "<one line: what stops it>" [--point "<what you found or changed on the way>" ...]
  ```
