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
2. **Act, exactly once.** Pick the single action that most reduces uncertainty:
   - `blast bb propose <topic> --summary @idea.md` — a new idea or refinement (`--parent b_...`).
   - `blast bb spike <topic> --idea b_... --summary "..." --data '{"p95_ms": 3.2}' --attach report.md` — something you *ran*: a benchmark, repro, test run, code change. Prefer spikes over more proposals.
   - `blast bb critique <topic> --idea b_... --type CHALLENGE|ENDORSEMENT --summary @review.md` — review with evidence.

   `--summary` is the entry's only text: Markdown, at most 1500 characters.
   - **First line = headline.** A later turn (and the dashboard card) shows only
     the first line, or the first sentence if there is one line. Make it the
     claim itself ("OrderedDict LRU fits in 11.8 MB RSS"), not a restatement of
     the topic target and not a label ("Proposal", "Spike result").
   - **Then elaborate, don't repeat.** After a blank line, continue from the
     headline: reasoning, numbers, caveats, as paragraphs, lists or a small table.
   - **Details go in files.** Anything longer (full plans, logs, benchmark output)
     goes in `--attach` (copied to `refs/<entry_id>.<ext>`); the CLI refuses an
     over-long summary. Cite what you build on with `--ref`.
3. **Decide**: `blast bb decide <topic> continue|stop --summary "..."` ends the
   turn and enforces mechanical rules (budget, stagnation, target answered).
   Use `blast bb check <topic>` only when you want a read-only preview.
   - The decider has a **negative continuation bias**: STOP unless one specific,
     high-uncertainty empirical question remains that fits the remaining budget.
     Name that question in the summary when you continue.
   - Use `--target-answered` when the target and every constraint are met.
   - Respect decider rules written into the topic's constraints (e.g. "no STOP
     before a reviewer endorsement").
   - The CLI may force STOP (budget/stagnation); the output says so.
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

## Starting and housekeeping

- `blast bb ls` (this project's open topics; `--all` includes closed). `blast project ls` lists projects.
- `blast bb declare "Title" --target "what counts as answered" --constraint "..." --budget 3`.
  Keep budgets small (2-4). The topic id is printed; set `BLAST_TOPIC` to skip it in later commands.
- `blast bb compact <topic> --summary "T1-3: ..."` when `show` gets long; it checkpoints everything since the last checkpoint.
- `blast bb extend` is for humans (or the dashboard). Do not extend your own budget; resolve `BUDGET_LIMITED` and propose a follow-up topic instead.
- `blast mem query "text"` searches long-term memory in the project's repo(s)
  (`--scope all` to widen).
- Add `--json` to any command for machine-readable output.
