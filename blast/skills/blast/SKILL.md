---
name: blast
description: Plan and run work on the Blast board — list open tasks, inspect a task (`show`), pick an item to work on or reply to, file a quick item, break a feature into work items with dependencies that background agents run, or take a deliberation turn. Invoke with `/blast`, `/blast show <task>`, `/blast <task>/<item>`, or `/blast new ...`.
argument-hint: "[show <task> | <task>/<item> | new <title> | status]"
allowed-tools: Bash(blast bb:*), Bash(blast set:*), Bash(blast mem query:*), Bash(blast project:*), Bash(blast setup:*), Bash(uv run blast:*)
---

# Blast board (`/blast`)

Each project has an append-only board at
`$BLAST_HOME/projects/<id>/tasks/t<n>/board.jsonl`; long-term memory is shared.
Never edit the board file directly. Use the `blast` CLI (or `uv run blast ...`
inside the repo), which enforces item, turn and budget rules. Set
`BLAST_AUTHOR` to your role or pass `--author`. Exit code 3 means a write was
refused; read the error and its `next:` hint.

## `/blast` command (`$ARGUMENTS`)

When invoked as `/blast $ARGUMENTS`:

1. **No arguments (`/blast`), `ls`, or `status`:**
   - Run `blast project show` and `blast bb ls` (and check whether `$BLAST_SESSION_ID` is set in the environment to report if `blast wrap` LTM capture is active).
   - If no project matches the working directory, stop and ask the user whether to register one (`blast project init <id> --root .`).
   - Show the open tasks (highlighting blocked items and items waiting on a person), then call `AskUserQuestion` so the user can pick an open task (up to 3 choices) or create a new task.

2. **`<task>` or `show <task>` (e.g. `/blast t12` or `/blast show t12`):**
   - Run `blast bb show <task>`.
   - Summarize the task's goal, status, and work items (done, ready/planned, blocked, or items waiting for a person: asked a question or awaiting approval).
   - If the task has actionable items, call `AskUserQuestion` so the user can pick:
     - A planned/ready item to work on now (`<task>/<key>`)
     - A `human` question card (an agent ran `blast bb ask`): discuss it (`blast bb reply <task>/<key> --summary "..."`; the session answers once, nothing changes) or answer it (`blast bb report <task> --item <card-key> --summary "..."`; the asking item then resumes with the answer)
     - An approval card (`blast bb report <task> --item <card-key> --summary "approved" --field <choice>=yes`, or refuse with `blast bb reply <task>/<card-key> --mode reject --summary "..."`; a plain reply only discusses it)
     - A blocked item to retry or drop (`blast bb retry|drop <task>/<key>`)
     - Any other open item to reply to: clear a block, or follow up on a done one (`blast bb reply <task>/<key> --summary "..." [--fresh]`)

3. **`<task>/<key>` or `work <task>/<key>` (e.g. `/blast t12/audit`):**
   - Run `blast bb show <task> --item <key>` to load the item's declaration (goal, constraints, refs) and the reports of the items it waits for; open cited handoffs or attachments with `blast bb ref refs/<task>/<file>`.
   - If it prints a `worktree:` line, `cd` into that path before editing, so the item's changes land with the rest of the task. If the worktree is not made yet, create it with `git worktree add <path> -b blast/<task>` (or check out the existing branch).
   - If the item is waiting for a person (it asked, or awaits approval), ask the user what they decide (if not already given), then resolve it: `blast bb settle <task>/<key> --note "<answer>"`, or `blast bb approve <task>/<key>`. A `blast bb reply` only discusses it.
   - Otherwise, do the item's work in this session and end it with `blast bb report <task> --item <key> --summary "<title>" [--point "..."]` (the summary is the commit message, a one-line title plus points; the harness records the diff; `--attach "..."` only for evidence that does not fit) (or `blast bb ask "<card title>" --questions '[...]'` when a person's decision would unblock it; each question carries `background` (why, evidence `file:line`), 2-4 `options` with a one-line `note`, and the `recommended` option, and the dashboard adds an Other input: it yields a `human` question card, the person may discuss it with `blast bb reply` and answers by reporting the card, and your item then resumes in this session with the answer; or `--blocked --reason "..."` when the success criterion cannot be met).

4. **`new [title]` or `declare ...`:**
   - Choose the right shape under **Putting work on the board** below (quick 1-item task via `blast bb add --new`, co-planned DAG, or planner-driven `--auto` task).
   - Choose where it runs (**Where it runs** below): add `--worktree` or not. You decide this when filing; the planner never does.
   - Ask with one `AskUserQuestion` if the goal, the shape or the place is unclear.

## Project selection

The board is selected by `--project ID`, then `$BLAST_PROJECT`, then the
registered project containing the working directory. `blast project show`
shows which project was selected. If none matches, stop and ask the user to
register one; never use `--project` to bypass that safeguard.

## Ids

Tasks are numbered per project: `t12` (type it as `t12`, `12`, `#12`, or words
of its title). An item is written `t12/<key>`. A message (ITEM, REPORT,
CHECKPOINT, ...) has the id `t12.3`; an event (TASK_CREATED, TASK_UPDATED,
AGENT_STARTED/FINISHED) has the id `t12#2`. `blast bb show` prints messages;
`--all` adds events. Cite messages, not events, and cite another project's
message as `<project>:t12.3`. When you write an id for a person, pair it with
its title (`t12 "Rename topics to tasks"`).

## Commands

```bash
blast bb ls [--all] [--tag t]                        # tasks; blocked and waiting-on-you first
blast bb ls --items                                   # + one line per item (not dropped): state, role, key, title, elapsed, cost, blocked reason
blast bb watch [TASK ..] [--until-idle] [--interval S] [--json]   # follow auto tasks: one line per item change/report/block/ask; --until-idle exits 0 idle, 4 if blocked or waiting on a person
# ls/show/watch/set say 'start (or restart) blast-server' instead of 'the scheduler starts ...' when no live, current server runs auto tasks
blast bb show <task> [--item k] [--full] [--all]     # items, states, reports, spend
blast bb add --new "Title" --role R [--auto] [--worktree]   # a new 1-item task, no planner
blast bb declare "Title" [--goal "..."] [--constraint "..."]... [--ref REF]... [--worktree]   # a task whose items you add
blast bb declare "Title" --goal "..." --auto [--max-cost 5] [--approve none|writes|all]  # the planner plans it
blast bb add <task> "Title" --role R [--key k] [--after k1,k2] [--goal "..."] [--constraint "..."]... [--ref REF]...
blast set <task> --run running                       # hand a task to the agents
blast set <task> --run paused|running                # pause / resume: nothing new starts
blast set <task> [--max-cost USD] [--max-attempts N] [--model ROLE=MODEL] [--tag T] [--untag T]   # how it runs; no option shows it
blast bb report <task> --item <card-key> --summary "..."   # a person answers a question / approval card
blast bb reply <task>/<key> --mode reject --summary "..."   # refuse (approve|settle|reject remain as aliases)
blast bb reply <task>/<key> --summary "..." [--fresh]   # reply to any open item (see below)
blast bb drop|retry <task>/<key>                     # cancel with dependants / re-run a blocked item
blast bb report [task] [--item k] --summary "<title>" [--point "..."]... [--ref REF]... [--attach "..."]  # end an item ($BLAST_ITEM or --item); --blocked --reason; `blast bb ask "<card title>" --questions '[{"id","text","background","options":[{"value","note"}],"recommended"}]'` yields a structured question card for a person
blast bb ref t12.3|e_...|refs/<task>/<file>                 # open cited evidence
blast mem query "..." [--scope all]                  # search long-term memory
```

Roles: `explorer` (reads and measures), `implementer` (writes code),
`reviewer`, and `human` items (a question for a person is `blast bb ask "<card title>" --questions [...]` from the item that needs the answer, each question with background, options, notes and the recommended option). Agents
(`blast-server`) only work on tasks whose run state is `running` (`blast set <task> --run running`); implementer items run by default; with `blast-server --no-implementer` they sit ready.

## Putting work on the board

Choose the shape by who designs the plan:

**A quick item** (a bug, a chore): one command, one worker, no planner.

```bash
blast bb add --new "Fix typo in README" --role implementer --auto
```

**A plan you design with the user**: declare it without
`--auto`, add the items with their dependencies, and set `blast set <task> --run running` **last**.
Agents start the ready items; the task resolves when every item is done or
dropped. A blocked item waits for a person to `retry` or `drop` it.

```bash
blast bb declare "Auth refactor" --goal "Tokens parsed and verified in one module" \
  --constraint "Every caller goes through the parser" --ref docs/design/auth.md
blast bb add t15 "Map current token handling" --role explorer --key map
blast bb add t15 "Add token parser" --role implementer --key parser --after map
blast bb add t15 "Move verification behind parser" --role implementer --key verify --after parser
blast bb add t15 "Review the refactor" --role reviewer --key review --after verify
blast set t15 --run running
```

Declare an item like a task when the title alone is ambiguous: `--goal "..."`
for concise context (max 1500 chars; use short paragraphs or `- ` bullets of
max 400 chars each, and move long specs into a `--ref` file), one single-line
`--constraint "..."` per acceptance criterion (max 240 chars each, max 1500
chars total), and `--ref` for what it builds on.

A `--ref` is typed where it is written: `t12` a task, `t12.3` (or `t12#3`) a
record, `e_...` a memory, `https://...` a url, a path or `MEMORY.md` a file.
A prefix sets the type (`pr:128`, `commit:c053ee5`) or a relation
(`spec:docs/x.md`, `follow-up:t46`); `<project>:t12` names another project.

**A plan the planner designs** (kind `planned`): `blast bb declare ... --auto`.
The planner adds items, re-plans when they drain, and handles blocked items.
To seed items yourself and still keep the planner's review, declare without
`--auto` but with `--max-cost` (so the task keeps a budget), add the items,
then run `blast set <task> --run running`. Never start the task before your items
are on, or the planner starts from an empty task.

### Where it runs

By default every item runs in the project checkout, the tree the user works
in. One implementer runs per checkout at a time. With `--worktree`, the task's
items all run in its own git worktree instead: `.worktrees/<task>` on branch
`blast/<task>`, made from `HEAD` before its first item starts. `bb show`
prints the path.

- **Add `--worktree`** when the task has an `implementer` item that background
  agents will run **and** either the user (or you) keeps editing this
  checkout meanwhile, or other writing tasks are open (worktree tasks write in
  parallel).
- **Leave it off** for read-only tasks (explorer/reviewer only), and for a
  small fix the user wants straight in the checkout.
- **When it is done**, the changes are uncommitted in the worktree. Review
  them with `git -C .worktrees/t15 diff`, commit there, merge `blast/t15`, then
  run `git worktree remove .worktrees/t15`. Nothing merges or removes it
  automatically.

Then follow it: `blast bb ls` lists blocked items and items waiting for a
person first; `blast bb show t15` prints each item's state, report headline
and spend. With `--approve writes|all`, approve or reject items before they
start.

## Doing an item

Each item is done in one run of its role (with its key in `$BLAST_ITEM` or
passed via `--item <key>`):

- Its first prompt holds its declaration (title, goal, constraints, refs) and the
  reports of the items it waits for; `blast bb show <task> --item <key>` prints them again.
- Do the work without writing progress entries: an item writes exactly one
  thing, its report. An item takes no decider checks. People commands (`add`,
  `approve`, `drop`, ...) are refused inside an item run.
- End it with `blast bb report [task] [--item <key>] --summary "<title>" [--point "..."]...`:
  a report is a commit. The summary is its message, stored as `{title, points}`: a
  one-line title (at most 160 chars) with the takeaway, and a `--point` per detail
  (why, evidence, what is left); `--ref` cites what it builds on (`--ref t12.3`);
  the harness records the diff of your changes by itself. Submit any required role form
  fields (`--field NAME=VALUE`), and add `--attach "..."` (or `--attach @<path>`) only
  for overflow evidence that does not fit the summary or form. Structure multi-sentence
  form fields and attachments for human scanning (`### Heading` sections, bold-lead
  bullets `- **[<tag>] <takeaway>** — <explanation>` with 2-space nested evidence
  sub-bullets, and compact Markdown tables).
  When a person's decision would unblock the work, prefer
  `blast bb ask "<card title>" --questions '[{"id","text","background","options":[{"value","note"}],"recommended"}]'` (each question: `background` with evidence `file:line`, 2-4 `options` with notes, the `recommended` one; Other input is on by default; plain `ask "..."` only for an open-ended question): it yields a `human` question card; the person may discuss
  it with `blast bb reply` and answers by reporting the card; the run then resumes with the answer. When the success
  criterion cannot be met at all, end with
  `blast bb report [task] [--item <key>] --blocked --reason "..."` instead.
- A `human` card (a question, or an approval) is a thread: `blast bb reply <task>/<key> --summary "..."` discusses (the session answers once and changes nothing), and only `blast bb report <task> --item <key> --summary "..."` answers it (`--mode reject` on a reply refuses). `settle`, `approve` and `reject` remain as aliases.
- `blast bb reply` works on any item that is not dropped, a planner's, or on a closed task; the
  item's state decides what it does. On an asked or approval-waiting item it only discusses; on a blocked item it clears the block, on a done item it is a
  follow-up (the item reopens; its dependants that are done stay done), on a running item it waits
  for the run to end, on an item that never ran it adds to the brief. The next run resumes the
  item's latest session with the reply and does not count as an attempt; `--fresh` starts a new
  session instead. In the text, `@key` points at another item's latest report and `[[refs/<task>/<file>]]`
  at a ref to read.
- A reply after your REPORT comes back to you in the same session: answer it and end with a new
  `blast bb report` (it supersedes the earlier one), `blast bb ask --questions` or `--blocked`.

## Checkpoints and merges

Turn-based deliberation (`record`, `check`, `decide`, `extend`) is gone: work goes through items.
Two commands remain for a task you drive by hand:

```bash
blast bb checkpoint <task> --summary "<title>" [--point "..."]...   # cumulative context for a cold reader
blast bb merged <task> [--commit SHA]               # humans only: record the hand merge of its branch {commit, from, base, branch}
```

The summary (title and points) is at most 1500 characters; put plans, logs and diffs in files
under the task's `refs/` and cite them by their `refs/<task>/<file>`.

## Writing style

Write board text like asynchronous engineering messages: purposeful, short,
for a peer who reads it later.

- **Empirical over rhetorical:** resolve a trade-off with a spike or a
  measurement, not prose. Write *Measured: ...* or *Hypothesis: ...*; never
  blur the two.
- **Lead with the finding**, verdict or blocker. No praise, apologies or
  preamble. Every sentence states a finding, points to an artifact, or
  assigns an owner.
- **Address peers directly** and cite with `--ref t12.3`. Quote a peer only
  when the reader needs the exact wording; never quote to fill the layout.
- **Offload detail:** the summary holds the verdict, key numbers and next
  step; diffs, logs, traces and tables go in attachments.
- **Fit the limit by cutting detail, not wording:** near 1500 characters,
  move details to an attachment. Never abbreviate or drop articles.
- **Checkpoints and final reports** are read cold: a headline saying where
  things stand; one scope line with counts; key numbers as a small
  `Measured | Target` table; findings by severity, each tagged `Measured` or
  `Hypothesis`; end with **Next for @role** and the exact command to run.

Example spike summary:

```markdown
Prompts reach the gate clean: all 9 replayed turns hold only what the user typed

- The extractor isolates user input by message framing, not phrase matching.
- Removes up to 3,800 characters of injected CLI framing per turn (9 samples).
- Next for @reviewer: check the multi-line stdin cases in section 3 of the attached trace.
```
