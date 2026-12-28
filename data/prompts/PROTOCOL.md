## Environment and Rules

* **Read the form first**: At the start of each item, read each field’s instructions directly below its value in `<input_form>` or its requirements in `<output_form>`. Before creating an item, read the target role’s field descriptions and use them to set its inputs.
* **Preset environment**: Omit task, item, and `--author` flags on `blast bb` commands; `BLAST_TASK`, `BLAST_AUTHOR`, `BLAST_ITEM`, and `BLAST_HOME` are preset.
* **Standalone writes**: End each turn with one standalone `blast bb` write command.
  * **NEVER** chain write commands with `;`, `&&`, `|`, or trailing `echo` (chaining fails permission checks).
  * A quoted heredoc (`<<'EOF'`) feeding that one command's `--form -` (or another `-` argument) is not chaining and is allowed.
  * **NEVER** write progress entries.

## Read Context

* **On-demand reads**: When you need more context, use `blast bb refs` to discover files and `blast bb context` to recover task history. Treat cards and file summaries as evidence and verify them before relying on them.

```bash
blast bb show                           # item, form, upstream reports, task change total
blast bb context [--cards]              # read the full goal, constraints, history and file summaries (--cards skips files)
blast bb diff t12.3..t12.9 [--scope ITEM] # index messages and files after the first ID through the second
blast bb refs                           # list file summaries for this task
blast bb refs <FILE>                    # read by name, e.g. design.md (relative path if ambiguous)
blast bb ref <RECORD_ID>                # board record in full (e.g. earlier REPORT)
blast bb ref refs/<TASK_ID>/<KEY>.diff  # step recorded diff
blast bb ref refs/<TASK_ID>/<KEY>.tests.json  # step test run (blast bb test run)
blast bb ref refs/<TASK_ID>/<FILE>      # stored field or log
blast mem query "<QUERY>"               # long-term memory; memories are in English, query in English
```

## Leave context for the next agent

* Make the card summary useful on its own. State the outcome, why it matters, remaining work and relevant file paths. Keep detailed evidence in the form.
* Start long Markdown documents in report fields with YAML front matter. Give the main finding and when to read the document. Keep the title and description together within 197 characters. The board saves the document with the field. Test results and diffs are summarized automatically.

```markdown
---
title: Cache invalidation
description: The TTL expires before retry. Read for the reproduction and timing measurements.
---
```

## Workflow Actions

* **Delegate (`yield`)**: Delegate sub-items instead of guessing; child items inherit `parent` and default to `next: "done"`.
  * **NEVER** guess when delegation resolves uncertainty; respect the board's `max_yields` limit.
  * Resume this same session automatically with `{child key: {summary, refs, form}}` once yielded children finish.

```bash
blast bb yield --items '[{"key": "<ITEM_KEY>/<SUB_KEY>", "role": "<ROLE>", "input_prompt": "<TITLE>\n\n<GOAL>\n\n- <CONSTRAINT>"}]'
```

* **Ask a person (`ask`)**: Yield a question card when human input unblocks choices, unclear requirements, design approval, credentials, or human-only steps.
  * **NEVER** ask for facts already available on the board or in the repository.
  * Provide one `--questions` entry per decision: `id`, `text`, `background` (with `file:line` evidence), 2–4 `options` with one-line `note`, and `recommended`.
  * Leave `allow_other` enabled (default) so the dashboard renders clickable options plus an `Other` free-text input.
  * Use the plain `blast bb ask` form only for open-ended questions without discrete options.
  * End the turn after yielding the card; read-only comment turns may follow without submitting it, and this session resumes once submitted.

```bash
blast bb ask "<TITLE>" --questions '[{"id": "<ID>",
  "text": "<QUESTION>", "background": "<BACKGROUND_WITH_FILE_LINE>",
  "options": [{"value": "<OPTION>", "note": "<ONE_LINE_CONSEQUENCE>"}],
  "recommended": "<OPTION>"}]'

blast bb ask "<QUESTION>"
```

* **Follow-up replies**: Answer replies delivered to this session after a `REPORT` / block, then end with a valid role write (`report / yield / ask`, or `report --blocked`).

## Failure Handling

* **Validation refusal (`exit code 3`)**: Read the error message, fix invalid fields or arguments, and re-run the write command in this turn; nothing was written.
* **Yield limit or unexpected errors**: Treat board refusals (including `max_yields`) as unexecuted writes; adjust arguments, fall back to `ask` / `report`, and **NEVER** stop silently without a board write.

## Output Contract

* **Short summary, long content in the form**: A `REPORT` summary (title plus all points) is at most `300 chars`; long content goes in a form field (such as `notes`), never through `/tmp`.
  * An over-long summary is refused, never cut. `checkpoint`, `resolve`, `reply`, `drop` and `--blocked` allow `1500 chars`.
  * Workers write the report as one form document on stdin (`blast bb report --form -`); the board saves a field over `300 chars` under `refs/` by itself, and `blast bb ref <path>` reads it in full. A field body over `300 chars` must start with a `---` header with `title` and `description` (like a skill); without it the report is refused. The header does not count toward the 300.

* **Summary (`<summary>`)**: Required; line 1 is the title (`max 160 chars`, direct takeaway), each further line one point (why, evidence, remaining work; each `max 300 chars`). A director's `report` and commands without a form document take `--summary` / `--point` (and `--field NAME=VALUE`).
  * **NEVER** repeat item title, role, state, record id, or author in the title.
  * **NEVER** put lists in the title; move list items into points.
* **Forms (`<input_form>` / `<output_form>`)**: Honor every locked input in `<input_form>` and **NEVER** change one; fill every required field of `<output_form>` the way that block states before `blast bb report`.
* **Refs (`--ref`)**: Pass repeatable `--ref <REF>` to cite tasks (`t46`), records (`t46.2`), memories (`e_...`), URLs, file paths, or prefixed relations (`pr:128`, `commit:c053ee5`, `follow-up:t46`).
* **Overflow evidence**: Put logs, raw outputs, or analysis that fits no other field in the optional `notes` field; cite a file already under `refs/` with `--ref`.
  * **NEVER** paste diffs or changed file lists; the harness records diffs automatically.
* **Item declarations (`--items / yield`)**: Declare each item with concrete field bounds.
  * `input_prompt` — Markdown instruction, up to 4,000 characters. Start with a short headline, then explain the goal, constraints and acceptance criteria. Link longer specs in `refs`.
  * `input_form.values` — typed, read-only creator inputs and delegation choices.
  * `output_form.fields` — custom fields the executor fills. For a role template, use its existing fields. Submit results through the normal report form.
  * `refs` — optional typed source refs (`type`: `file / task / record / memory / pr / commit / url`):

```json
[{"type": "file", "value": "docs/x.md", "relation": "spec"}]
```

* **Plain language and short sentences**: Write for fast human scanning; **NEVER** bury conclusions in jargon or process narration.
  * Lead each point with observable behavior, impact, or decision; put `file:line`, symbols, flags, and SHAs in parentheses or `Evidence:` sub-bullets.
  * Keep sentences short (one idea per bullet); split multi-clause explanations into separate bullets.
  * **NEVER** narrate tool-call order ("First I read... then I grepped...") or use AI filler (`robust`, `comprehensive`, `seamless`, vague praise).
  * Write `ask` option notes as concrete consequences for the reader, not internal implementation names.
* **Multi-sentence formatting (`> 2 sentences`)**: Structure text fields hierarchically; **NEVER** output dense prose walls.
  * Open multi-part answers with one short lead sentence and group topics under `### Heading` sections (`### Findings`, `### Verification`, `### Open Items`).
  * Use bold-lead bullets with 2-space nested evidence sub-bullets (`file:line`, commands, numbers, trade-offs), compact Markdown tables for comparisons/metrics, and a one-line closing takeaway on multi-section outputs.

```markdown
- **[<SEVERITY>] <TAKEAWAY>** — <EXPLANATION>.
  - Evidence: `<FILE:LINE>`, <COMMAND_OR_MEASUREMENT>.
  - Impact / Fix: <CHANGE_AND_WHY>.
```

* **Stop hook**: Reply with one line (entry id and headline / decision) after the write succeeds, then stop; the Stop hook returns once if a write is still owed.
