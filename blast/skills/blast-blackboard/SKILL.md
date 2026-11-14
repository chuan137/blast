---
name: blast-blackboard
description: Plan and run work on the Blast board — file a quick item, break a feature into work items with dependencies that background agents run, do or report an item, answer or approve items. Also covers deliberation turns (propose / spike / critique, then decide). Use when asked to put work on the board, add items, let Blast run something, work on a task (t12, #12, or an older t_... id), or take a turn.
---

# Blast board

Each project has an append-only board at
`$BLAST_HOME/projects/<id>/blackboard.jsonl`; long-term memory is shared.
Never edit the board file directly. Use the `blast` CLI (or `uv run blast ...`
inside the repo), which enforces item, turn and budget rules. Set
`BLAST_AUTHOR` to your role or pass `--author`. Exit code 3 means a write was
refused; read the error and its `next:` hint.

## Project selection

The board is selected by `--project ID`, then `$BLAST_PROJECT`, then the
registered project containing the working directory. `blast project show`
shows which project was selected. If none matches, stop and ask the user to
register one; never use `--project` to bypass that safeguard.

## Ids

Tasks are numbered per project: `t12` (type it as `t12`, `12`, `#12`, or words
of its title). An item is written `t12/<key>`. A message (ITEM, REPORT,
PROPOSE, ...) has the id `t12.3`; an event (TASK_CREATED, TASK_UPDATED,
AGENT_STARTED/FINISHED) has the id `t12#2`. `blast bb show` prints messages;
`--all` adds events. Cite messages, not events, and cite another project's
message as `<project>:t12.3`. When you write an id for a person, pair it with
its title (`t12 "Rename topics to tasks"`).

## Commands

```bash
blast bb ls [--all] [--tag t]                        # tasks; blocked and waiting-on-you first
blast bb show <task> [--item k] [--full] [--all]     # items, states, reports, spend
blast bb add --new "Title" --role R [--auto]         # a new 1-item task, no planner
blast bb declare "Title" --target "..." --kind manual   # a task whose items you add
blast bb declare "Title" --target "..." --auto [--max-cost 5] [--approve none|writes|all]  # the planner plans it
blast bb add <task> "Title" --role R [--key k] [--after k1,k2] [--payload JSON]
blast bb tag <task> --add auto                       # hand a task to the agents
blast bb hold|release <task>                         # pause / resume: nothing new starts
blast bb approve|reject|reply <task>/<key>           # approve, refuse (--reason), answer (--summary)
blast bb drop|retry <task>/<key>                     # cancel with dependants / re-run a blocked item
blast bb report --summary "..." --handoff "..."      # end your item ($BLAST_ITEM); --blocked --reason
blast bb ref t12.3|e_...|refs/<file>                 # open cited evidence
blast mem query "..." [--scope all]                  # search long-term memory
```

Roles: `explorer` (reads and measures), `implementer` (writes code),
`reviewer`, `human` (a question or task for a person). Agents
(`blast-server`) only work on tasks tagged `auto`.

## Putting work on the board

Choose the shape by who designs the plan:

**A quick item** (a bug, a chore): one command, one worker, no planner.

```bash
blast bb add --new "Fix typo in README" --role implementer --auto
```

**A plan you design with the user** (kind `manual`): declare it without
`--auto`, add the items with their dependencies, and tag it `auto` **last**.
Agents start the ready items; the task resolves when every item is done or
dropped. A blocked item waits for a person to `retry` or `drop` it.

```bash
blast bb declare "Auth refactor" --target "Tokens parsed and verified in one module" --kind manual
blast bb add t15 "Map current token handling" --role explorer --key map
blast bb add t15 "Add token parser" --role implementer --key parser --after map
blast bb add t15 "Move verification behind parser" --role implementer --key verify --after parser
blast bb add t15 "Review the refactor" --role reviewer --key review --after verify
blast bb tag t15 --add auto
```

Give each item a payload when the title alone is ambiguous:
`--payload '{"target": "...", "success": "..."}'`.

**A plan the planner designs** (kind `planned`): `blast bb declare ... --auto`.
The planner adds items, re-plans when they drain, and handles blocked items.
To seed items yourself and still keep the planner's review, declare without
`--auto` but with `--max-cost` (so the task keeps a budget), add the items,
then tag `auto`. Never tag `auto` before your items
are on, or the planner starts from an empty task.

Then follow it: `blast bb ls` lists blocked items and items waiting for a
person first; `blast bb show t15` prints each item's state, report headline
and spend. With `--approve writes|all`, approve or reject items before they
start.

## Doing an item

Each item is done in one run of its role, with its key in `$BLAST_ITEM`:

- Its first prompt holds its payload (target, `Success:` criterion) and the
  reports of the items it waits for; `blast bb show --item <key>` prints them again.
- Do the work without writing progress entries: an item writes exactly one
  thing, its report. An item takes no decider checks. People commands (`add`,
  `approve`, `drop`, ...) are refused inside an item run.
- End it with `blast bb report --summary "..." --handoff "..."`: what you
  found and the handoff for whoever comes next. Write the handoff with minimal
  styling (short paragraphs, flat `-` lists, inline `` `file:line` ``; no `#`
  title banner, metadata header, horizontal rules, tables, or heavy bolding).
  When the success criterion cannot be met, end with
  `blast bb report --blocked --reason "..."` instead.
- A `human` item is answered with `blast bb reply <task>/<key> --summary "..."`.

## Deliberation turns

A task without items can be deliberated one budget-bounded turn at a time.
Use this only when asked to take a turn or decide.

```bash
blast bb declare "Title" --target "..." --constraint "..." --budget 3
blast bb record <task> --kind propose|spike|critique --summary "..." [--attach f] [--ref t12.3]
blast bb check <task>                               # preview stop rules (read-only)
blast bb decide <task> continue|stop --summary "..."
blast bb checkpoint <task> --summary "..."          # cumulative context for a cold reader
blast bb extend <task> --turns 1                    # humans only
```

1. **Read**: `blast bb show <task>` (`--ltm` on turn 1, `--full` for bodies).
2. **Record** the contribution that most reduces uncertainty. Link it:
   `propose --link refines=t12.3`, `spike --link tests=t12.3`,
   `critique --link reviews=t12.3 --verdict CHALLENGE|ENDORSEMENT`. The summary
   is at most 1500 characters; put plans, logs and diffs in `--attach` files
   (copied into `refs/`; cite them by their `refs/<path>`).
3. **Decide**: default to CONTINUE; STOP only when the target and constraints
   are met, with the evidence cited. A mechanical stop may override the
   verdict; if work remains, say so and ask a person to `extend` the budget.
4. **Checkpoint** when a settled decision or learning should carry forward.

A Stop hook blocks session end while a turn lacks its decider check.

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
