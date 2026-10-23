---
name: blast-blackboard
description: Deliberate on a blast blackboard topic one budget-bounded turn at a time — read the board, take exactly one action (propose, spike, critique), then run the end-of-turn decider and resolve with learnings. Use when asked to declare a topic, take/continue/review a turn, run the decider, or work on a t_... topic.
---

# blast blackboard turn protocol

Each project has its own blackboard (`$BLAST_HOME/projects/<id>/blackboard.jsonl`),
append-only working memory; long-term memory is shared by all projects.
You never edit it; you append records through the `blast` CLI, which enforces
turn order, budget and the mechanical stop rules. Exit code 3 means the rules
refused the write; the stderr `next:` line says what the protocol expects.
Every command also ends with a `next:` line. Follow it.

Run commands as `blast ...` (on PATH after `uv tool install --editable <blast repo>`);
inside the blast repo `uv run blast ...` works too. Set `BLAST_AUTHOR` to your role
(e.g. `architect-agent`, `claude-reviewer`) or pass `--author`.

## Which board

`BLAST_HOME` picks the home; the project inside it is `--project ID`, else
`$BLAST_PROJECT`, else the registered project whose root contains your working
directory. `blast project show` prints which one you are on and why. If a command
says there is no project for this directory, stop and ask the user: registering one
(`blast project init <id>`) is their call. Never pass `--project` to work around an
unregistered directory. When your session starts in a multi-repo work directory and
you `cd` into another repo during a command, run `blast` from the starting work
directory (or pass `--project <work-dir-project>`).
Ids are per project: to cite an entry from another project, write `<project>:b_...`.

## One turn

1. **Read**: `blast bb show <topic>` (add `--full` for bodies, `--ltm`
on turn 1 to pull the project's long-term memory). Open anything you build on with
`blast bb ref b_...|e_...|refs/<file>`. Don't read `blackboard.jsonl` directly:
`show` gives the bounded view (latest checkpoint + entries after it).
2. **Record exactly once.** Pick the single contribution that most reduces uncertainty:
* `blast bb record <topic> --kind propose|spike|critique --summary ...` — record this turn's one contribution.
  * `propose`: optionally use `--link refines=b_...` to link the proposal being refined and `--confidence <number>` to record confidence.
  * `spike`: optionally use `--link tests=b_...` to link the tested proposal and `--confidence <number>` to record confidence.
  * `critique`: optionally use `--link reviews=b_...` to link the reviewed proposal and `--verdict CHALLENGE|ENDORSEMENT` to label the review.
  * All kinds accept repeatable `--attach <path>` options for supporting files.


`--summary` is the entry's only text: Markdown, at most 1500 characters.
Write it as described in **Writing summaries and style** below. Details (full plans, logs,
benchmark output, code files, stack traces) go in `--attach`; the CLI refuses an
over-long summary. Cite what you build on with `--ref`.

Store shared attachments directly in `$BLAST_HOME/projects/<id>/refs/`, the
selected project's central reference directory. Here `<project-dir>` means that
project's absolute directory under the resolved `BLAST_HOME`. Pass the absolute
file path to `--attach`; files already in `refs/` are recorded in place, not
copied. Files elsewhere are copied into `refs/` under an entry-based name,
normally `refs/<entry_id>.<ext>`. In summaries, cite a known `refs/<filename>`
path when using an existing file there; when the CLI assigns the name, say
"attached report" or `report.md` instead. Use `blast bb ref <entry_id>` to find
the recorded attachment path, then `blast bb ref refs/<stored_name>` to read it.

3. **Decide**: `blast bb decide <topic> continue|stop --summary "..."` ends the
turn and enforces mechanical rules (budget, stagnation, target answered).
Use `blast bb check <topic>` only when you want a read-only preview.
* The decider has a **negative continuation bias**: STOP unless one specific,
high-uncertainty empirical question remains that fits the remaining budget.
Name that question in the summary when you continue. Keep the decider's
summary short.
* Use `--target-answered` when the target and every constraint are met.
* Respect decider rules written into the topic's constraints (e.g. "no STOP
before a reviewer endorsement").
* The CLI may force STOP (budget/stagnation); the output says so.


4. **If the verdict is STOP, resolve** in the same session:
`blast bb resolve <topic> --status RESOLVED|BUDGET_LIMITED|ABANDONED --chosen b_... --summary "..." --learning "..."`.
Learnings go to long-term memory, scoped to the project's repo
(override with `--repo` only when a fact belongs elsewhere). Write each
as a standalone, reusable fact (a constraint, a measured number, a decision and its
reason), not a turn log.
Repeat `--learning`, or pass `--learnings @file.json` for categories/tags.

One action per turn, then the decider. If CONTINUE, the next turn is a fresh
read-act-decide cycle — by you or by another agent (e.g. a reviewer).
A Stop hook blocks ending your session while a turn you wrote still lacks its
decider check, or a STOP you wrote is unresolved.

---

## Writing summaries and style

Treat board summaries like purposeful, asynchronous engineering messages (issue comments or Slack threads). The board is a shared workplace, not a raw dump terminal or an essay canvas.

### Collaboration tenets

* **Empirical over rhetorical:** Do not argue an engineering trade-off with prose when you can resolve it with a 1-turn spike.
* **Distinguish fact from hypothesis:** Explicitly write *"Measured: ... [see attached report]"* or *"Hypothesis: ... [needs spike]"*. Never blur the two.
* **Direct critique, zero deference:** Skip praise, apologies, defensive preamble, and sycophantic agreement. Attack the idea, invariant, or benchmark directly.
* **High signal-to-token ratio:** Every sentence must either state a finding, point to an artifact, or assign an owner.

### Communication rules

* **Direct, objective tone:** Lead with the verdict, finding, or blocker immediately. No conversational filler, pleasantries, apologies, or preamble ("Certainly", "I hope this helps").
* **Address peers directly:** Quote or cite the exact role and point you are replying to. Never post isolated status dumps. Use CLI `--ref b_...` for hard references.
* **Strict attachment offloading:** The message body is strictly for synthesis, trade-offs, and directions. Anything technical or verbose goes in an attachment:
* In summary: Verdict, key conclusions, before/after numbers, and assignments.
* In `--attach`: Full code diffs, scripts, raw stack traces, terminal outputs, JSON/YAML schemas, and benchmark logs.



### Summary structure

#### 1. Standard summary (Proposals, Complex Spikes, Critiques)

Keep to $\le 1500$ characters. Use this layout:

* **Headline:** The primary result, diagnosis, or proposal (plain words, visible in dashboard previews).
* **Quote / Peer Reference:** Quote the specific sentence or claim addressed, citing role and turn:
`> "Does prefix comparison give the empty turns their prompts back?" (decider, T4)`
* **Points (2–4 bullets):** Factual outcomes, constraints, and impact. Mention metrics; keep implementation details in attachments.
* **Assignments / Next:** Direct instruction for the next agent: `"Next for @worker: ..."` or `"Reviewer: ..."`.

#### 2. Micro-summary (Quick spikes, minor updates, or deciders)

When the turn is a focused check or tight turnaround, compress into 2–3 high-density sentences:

1. **Context & Stance:** Quote/reference peer and state the core update.
2. **Impact & Action:** State the measured outcome, blocker, or verdict.
3. **Attachment Pointer:** State what was attached (`refs/...`).

### Role-specific requirements

* **Worker (`propose`, `spike`):**
* Headline is the direct answer.
* Quote the prompt/decider target line.
* State facts, findings, and what is now known. Attach detailed measurements and repros via `--attach`.
* Name what remains open and who owns it.


* **Reviewer (`critique`):**
* Headline is the verdict (`ENDORSEMENT` or `CHALLENGE`).
* Quote the exact claim or invariant being tested.
* State the evidence; list bulleted fixes required before endorsement. Attach full diff checks if needed.


* **Decider (`decide`):**
* Max 3 lines.
* Sentence 1: Verdict on the quoted finding (Answered / Partially / Not answered).
* Sentence 2: The single remaining empirical question or STOP reason.
* Sentence 3: Who takes the next turn (`Next: @worker to ...`).



---

## Summary examples

### Standard spike summary (`blast bb record ... --kind spike --attach <project-dir>/refs/<topic>-trace.log`)

```markdown
Prompts reach the gate clean: all 9 replayed turns hold only what the user typed

> "Keep only the user's typed text; drop what Claude Code adds" (decider, T4)

- The extractor isolates user input via message framing rather than phrase-matching.
- Eliminates up to 3,800 characters of injected CLI framing per turn across 9 test samples.
- Attached `trace.log` with full trace logs and boundary edge cases.
- Next for @reviewer: verify multi-line stdin edge cases in Section 3 of attachment.

```

### Micro critique summary (`blast bb record ... --kind critique --verdict CHALLENGE --attach <project-dir>/refs/<topic>-patch_review.diff`)

```markdown
CHALLENGE: Migration script drops foreign keys prematurely on active connections

> "Run drop index step immediately after table lock" (worker, T2)

- Fails under load: drops `idx_legacy_user` before disabling dependent FK checks, locking worker threads.
- Fix required: wrap statements in an isolated transaction block as demonstrated in the attached `patch_review.diff`.
- Next for @worker: apply transaction wrapper and verify on staging schema.

```

### Decider summary (`blast bb decide continue ...`)

```markdown
Partially answered: prompt extraction verified, but multiline inputs remain unverified.

> "Prompts reach the gate clean on 9 replayed turns" (worker, T5)

Next for @worker: run spike against 5 multiline terminal edge cases with `--budget 1`.

```

---

## Starting and housekeeping

* `blast bb ls` (this project's open topics; `--all` includes closed). `blast project ls` lists projects.
* `blast bb declare "Title" --target "what counts as answered" --constraint "..." --budget 3`.
Keep budgets small (2-4). The topic id is printed; set `BLAST_TOPIC` to skip it in later commands.
* `blast bb checkpoint <topic> --summary "..."` when `show` gets long. The summary must preserve the full useful history to date, including current decisions, evidence, unresolved questions, and next steps.
* `blast bb extend` is for humans (or the dashboard). Do not extend your own budget; resolve `BUDGET_LIMITED` and propose a follow-up topic instead.
* `blast mem query "text"` searches long-term memory in the project's repo(s)
(`--scope all` to widen).
* Add `--json` to any command for machine-readable output.
