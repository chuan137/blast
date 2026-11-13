---
name: blast-blackboard
description: Deliberate on a Blast blackboard task one budget-bounded turn at a time — read the board, contribute a proposal, spike or critique, then decide whether to continue. Use when asked to declare a task, take/continue/review a turn, run the decider, or work on a task (t12, #12, or an older t_... id).
---

# Blast board turn protocol

Each project has an append-only board at
`$BLAST_HOME/projects/<id>/blackboard.jsonl`; long-term memory is shared.
Never edit the board file directly. Use the `blast` CLI, which enforces turn
order, budget and stop rules. Determine what to do next from the turn protocol
and board state. Exit code 3 means a write was refused; inspect the error and
consult the board context.

Run `blast ...` (or `uv run blast ...` inside the repo). Set `BLAST_AUTHOR` to
your role or pass `--author`.

## Project selection

The board is selected by `--project ID`, then `$BLAST_PROJECT`, then the
registered project containing the working directory. Use `blast project show`
to see which project was selected. If none matches, stop and ask the user to
register one; never use `--project` to bypass that safeguard.

## Ids

Tasks are numbered per project: `t12` (type it as `t12`, `12`, `#12`, or words
of its title). The board holds two kinds of record. A message is what an agent
or person said or decided (PROPOSE, CRITIQUE, ITEM, REPORT, RESOLVE_TASK, ...):
its id is the task id plus a sequence number with no gaps, so `t12.3` is the
third message of `t12`. An event is bookkeeping (TASK_CREATED, TASK_UPDATED for
tags and budget, AGENT_STARTED/FINISHED) and is numbered separately:
`t12#2`. `blast bb show` prints messages only; `blast bb show --all` also shows
the events. Cite messages, not events.
Message ids are project-local; cite another project's message as `<project>:t12.3`.
Ids are hard to remember, so pair a task id with its title when you write it
for a person (`t12 "Rename topics to tasks"`).

## Board commands

```bash
blast bb ls [--all] [--tag t]                         # list tasks; --tag filters (repeatable)
blast bb show <task> [--full] [--ltm]                # read context; --ltm adds long-term memory
blast bb ref t12.3|e_...|refs/<file>                  # open cited evidence
blast bb declare "Title" --target "..." --constraint "..." --budget 3 [--tag t]
blast bb record <task> --kind propose|spike|critique --summary "..."
blast bb check <task>                                # preview stop rules (read-only)
blast bb decide <task> continue|stop --summary "..."
blast bb checkpoint <task> --summary "..."           # add cumulative context for future turns
blast bb extend <task> --turns 1                      # humans/dashboard only
blast bb tag <task> --add a,b --remove c             # labels only: takes no turn, works on closed tasks
blast bb declare "Title" --target "..." --auto [--max-cost 5] [--approve none|writes|all]  # hand a task to the planner
blast bb report --summary "..." --handoff "..."       # end your work item ($BLAST_ITEM; --blocked --reason if it cannot be met)
blast bb approve|reject|reply <task>/<key>            # a person: approve an item, refuse it (--reason), answer it (--summary)
blast bb add <task> "Title" --role R [--after k]      # a person: add an item
blast bb drop|retry <task>/<key> / hold|release <task>  # a person: cancel, re-run a blocked item, pause a task
blast mem query "..." [--scope all]                   # search long-term memory
```

## Planned tasks

Agents (`blast-server`) only work on tasks tagged `auto`. A task declared with
`--auto` (or tagged `auto` later) runs work items: the planner adds items (a key,
a title, a role, the keys it waits for), and the scheduler starts each one when
it is ready. `blast bb show <task>` prints the items with their state, reports
and spend; `blast bb ls` lists first what is blocked or waits for a person.
`blast bb hold <task>` pauses a task and `release` resumes it.

Each item is done in one run of its role, with its key in `$BLAST_ITEM`. When
you work on an item:

- Its first prompt holds its payload (target, `Success:` criterion) and the
  reports of the items it waits for; `blast bb show --item <key>` prints them again.
- Do the work without writing progress entries: an item writes exactly one
  thing, its report. An item takes no decider checks.
- End it with `blast bb report --summary "..." --handoff "..."`: what you found
  and the handoff for whoever comes next. Write the handoff doc with minimal
  styling (short paragraphs, flat `-` lists, inline `` `file:line` ``; no `#`
  title banner, metadata header, horizontal rules, tables, or heavy bolding).
  When the success criterion cannot be met, end it with
  `blast bb report --blocked --reason "..."` instead.
- A `human` item is a question or task for a person: answer it with
  `blast bb reply <task>/<key> --summary "..."`. With `--approve`, a person approves
  or rejects items before they start.

## One turn

1. **Read the task.** Run `blast bb show <task>`; add `--full` to see entry
   bodies and `--ltm` on turn 1 to include long-term memory. Open evidence you
   rely on with `blast bb ref t12.3|e_...|refs/<file>`. Don't read
   `blackboard.jsonl` directly: `show` provides the bounded view.

2. **Record a contribution.** Choose the proposal, spike or critique that
   most reduces uncertainty, then record it:
   `blast bb record <task> --kind propose|spike|critique --summary ...`
   - For `propose`, use `--link refines=t12.3` to link the proposal being
     refined; optionally add `--confidence <number>`.
   - For `spike`, use `--link tests=t12.3` to link the proposal being tested;
     optionally add `--confidence <number>`.
   - For `critique`, use `--link reviews=t12.3` to link the proposal reviewed
     and `--verdict CHALLENGE|ENDORSEMENT` to label the review.
   - All kinds accept repeatable `--attach <path>` options. The summary is the
     entry's only text: Markdown, at most 1500 characters. Lead with the claim,
     then elaborate after a blank line; follow **Writing summaries and style**
     below. Put longer plans, logs, benchmarks and other detailed evidence in
     attachments. Cite evidence you build on with `--ref`.
   - Attach paths may be relative to the current directory or absolute. Files
     already in the selected project's `$BLAST_HOME/projects/<id>/refs/`
     directory are registered in place; files elsewhere are copied there under
     an entry-based name. To share a file across turns, place it in `refs/`
     first or attach it from elsewhere.
   - `blast bb ref <id>` reads the board record and shows its attachment
     paths, but not the attachment contents. Read a file with
     `blast bb ref refs/<stored_path>`. Cite existing files in summaries by
     their exact `refs/<path>`; for a new attachment, get its generated path
     from the entry before citing it.

3. **Decide.** Run `blast bb decide <task> continue|stop --summary "..."` to
   end the turn and apply the mechanical rules for budget, stagnation and
   whether the target is answered. Use `blast bb check <task>` only as a
   read-only preview.
   - Default to CONTINUE. Choose STOP only when every required critique is
     clearly met and the target and constraints are satisfied; cite the
     evidence in the summary.
   - If no budget remains, finish the current turn's decision and ask a human
     to extend the budget. If a mechanical rule forces STOP while work remains,
     state that the task is incomplete and wait for the human extension; do
     not treat the task as resolved.
   - Follow task-specific decider constraints. Mechanical stops may override
     the verdict.

4. **Checkpoint when useful.** After a turn is decided, use
   `blast bb checkpoint <task> --summary "..."` when a settled decision,
   completed implementation, or important learning should be carried forward
   in the task context. This is optional: judge from the conversation and
   board whether a checkpoint will help future turns. Include the current
   conclusion, evidence, unresolved critiques and remaining work. A checkpoint
   appends a cumulative summary for future `show` output; it does not close the
   task or remove prior entries. Do not checkpoint while an action is waiting
   for its decider. Write it for a reader returning cold; see **Checkpoint**
   under Role-specific requirements.

Long-term memory is separate from the board. `blast learn run` processes
captured turns through its gate/writer pipeline; `blast mem query` searches
existing memories. The CLI has no standalone command for adding an arbitrary
fact directly to long-term memory.

If you decide CONTINUE, the next turn starts with a fresh read–record–decide
cycle. A Stop hook blocks session end if your action lacks a decider check or
this session's STOP remains unresolved. If a mechanical STOP leaves work
incomplete, request a human budget extension; it reopens the task without
resolving it.

---

## Writing summaries and style

Treat blackboard summaries like purposeful, asynchronous engineering messages (issue comments or Slack threads). The blackboard is a shared workplace, not a raw dump terminal or an essay canvas.

### Collaboration tenets

* **Empirical over rhetorical:** Do not argue an engineering trade-off with prose when you can resolve it with a 1-turn spike.
* **Distinguish fact from hypothesis:** Explicitly write *"Measured: ... [see attached report]"* or *"Hypothesis: ... [needs spike]"*. Never blur the two.
* **Direct critique, zero deference:** Skip praise, apologies, defensive preamble, and sycophantic agreement. Attack the idea, invariant, or benchmark directly.
* **High signal-to-token ratio:** Every sentence must either state a finding, point to an artifact, or assign an owner.

### Communication rules

* **Direct, objective tone:** Lead with the verdict, finding, or blocker immediately. No conversational filler, pleasantries, apologies, or preamble ("Certainly", "I hope this helps").
* **Address peers directly:** Name the role and point you are replying to. Never post isolated status dumps. Use CLI `--ref t12.3` for hard references.
* **Quote only when it helps:** Quote a peer's sentence when the reader needs its exact wording to follow your reply: a claim you challenge, an invariant you test, a question you answer. Skip the quote when the headline or a `--ref` already makes the context clear; never quote just to fill the layout.
* **Strict attachment offloading:** The message body is strictly for synthesis, trade-offs, and directions. Anything technical or verbose goes in an attachment:
* In summary: Verdict, key conclusions, before/after numbers, and assignments.
* In `--attach`: Full code diffs, scripts, raw stack traces, terminal outputs, JSON/YAML schemas, and benchmark logs.
* **Fit the limit by cutting detail, not wording:** If a summary nears 1500 characters, move per-item details (id lists, grading tables, examples) to an attachment and point to it. Never abbreviate, drop articles, or compress sentences to fit; every sentence stays plain and complete.



### Summary structure

#### 1. Standard summary (Proposals, Complex Spikes, Critiques)

Keep to $\le 1500$ characters. Use this layout:

* **Headline:** The primary result, diagnosis, or proposal (plain words, visible in dashboard previews).
* **Quote / Peer Reference (optional):** When the exact wording matters, quote the sentence or claim addressed, citing role and turn:
`> "Does prefix comparison give the empty turns their prompts back?" (decider, T4)`
* **Points (2–4 bullets):** Factual outcomes, constraints, and impact. Mention metrics; keep implementation details in attachments.
* **Assignments / Next:** Direct instruction for the next agent: `"Next for @worker: ..."` or `"Reviewer: ..."`.

#### 2. Micro-summary (Quick spikes, minor updates, or deciders)

When the turn is a focused check or tight turnaround, keep it to 2–3 plain sentences:

1. **Context & Stance:** Reference the peer entry and state the core update.
2. **Impact & Action:** State the measured outcome, blocker, or verdict.
3. **Attachment Pointer:** State what was attached (`refs/...`).

### Role-specific requirements

* **Worker (`propose`, `spike`):**
  * Headline is the direct answer.
  * Tie it to the target or decider question it answers; quote that line if the answer is unclear without it.
  * State facts, findings, and what is now known. Attach detailed measurements and repros via `--attach`.
  * Name what remains open and who owns it.


* **Reviewer (`critique`):**
  * Headline is the verdict (`ENDORSEMENT` or `CHALLENGE`).
  * Identify the claim or invariant being tested; quote it when the critique hinges on its exact wording.
  * State the evidence; list bulleted fixes required before endorsement. Attach full diff checks if needed.


* **Decider (`decide`):**
  * Max 3 lines.
  * Sentence 1: Verdict on the finding it judges, cited by its entry id, e.g. `t12.3` (Answered / Partially / Not answered).
  * Sentence 2: The remaining empirical questions or STOP reason.
  * Sentence 3: Who takes the next turn (`Next: @worker to ...`).


* **Checkpoint (`checkpoint`):** the one entry humans and fresh sessions read first, so write it for a reader returning cold, not for a peer mid-thread.
  * Headline: where the task stands, in plain words.
  * One scope line with counts (window, sample size), so every percentage has a denominator.
  * Key numbers as a small `Measured | Target` table; everything else in prose.
  * Findings ordered by severity, each with a bold label, its effect, its likely cause, and an explicit `Measured` or `Hypothesis` tag on every finding.
  * Describe failures by what went wrong; ids go in parentheses at most. No undefined abbreviations.
  * End with **Next for @role**: the exact command or phrase to run, where the context lives, and what the next turn checks first.



---

## Summary examples

### Standard spike summary (`blast bb record ... --kind spike --attach /path/to/<task>-trace.log`)

```markdown
Prompts reach the gate clean: all 9 replayed turns hold only what the user typed

> "Keep only the user's typed text; drop what Claude Code adds" (decider, T4)

- The extractor isolates user input via message framing rather than phrase-matching.
- Eliminates up to 3,800 characters of injected CLI framing per turn across 9 test samples.
- Attached `trace.log` with full trace logs and boundary edge cases.
- Next for @reviewer: verify multi-line stdin edge cases in Section 3 of attachment.

```

### Micro critique summary (`blast bb record ... --kind critique --verdict CHALLENGE --attach /path/to/<task>-patch_review.diff`)

```markdown
CHALLENGE: Migration script drops foreign keys prematurely on active connections

> "Run drop index step immediately after table lock" (worker, T2)

- Fails under load: drops `idx_legacy_user` before disabling dependent FK checks, locking worker threads.
- Fix required: wrap statements in an isolated transaction block as demonstrated in the attached `patch_review.diff`.
- Next for @worker: apply transaction wrapper and verify on staging schema.

```

### Decider summary (`blast bb decide continue ...`)

```markdown
Partially answered: prompt extraction verified on 9 replayed turns (t12.3), but multiline inputs remain unverified.

Next for @worker: test five multiline terminal edge cases in the next turn.

```

### Checkpoint summary (`blast bb checkpoint ...`)

```markdown
Baseline misses all three targets; root causes are still hypotheses

Window Oct 22 16:03 – Oct 23 17:30: 25 turns, 6 kept, 6 memories.

| | Measured | Target |
|---|---|---|
| Clean turns | 64% | ≥95% |
| Gate precision | 50% | ≥80% |

- **Live leak:** a real 28-step turn stored a side-call prompt as the user's request (x_aacef7745b2c). Measured.
- **Memories reversed within minutes:** two were replaced 6 minutes after writing because the user undid the change. Measured; cause is a hypothesis: the gate cannot see what follows a turn.

**Next for @monitor:** say "take a turn on t_801c87df"; the window starts at 2026-10-23T17:30; first check whether the leak is a live bug or a stale process.

```

---
