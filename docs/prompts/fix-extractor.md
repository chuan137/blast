# Extractor fix loop: one iteration per run

> **Out of date (2026-11-21).** This loop drives a deliberation task (`declare --budget`, `bb record --kind spike`, `bb decide`); those commands are removed. Rewrite it as a task with one item per iteration before using it again.

Run this prompt repeatedly in **one Claude Code session**, with the built-in self-paced loop
(`/loop` without an interval) or a Ralph loop. Each run is **exactly one iteration = one blast turn**: fix one thing (or build what the fixing needs), then run a spike that
collects and analyses data, record the result on the board, run the decider, stop.

Don't rely on what you remember from earlier iterations: the state lives on the board task and in git.
Each spike saves that iteration's full JSON audit report under `refs/`, so the board preserves a consistent evidence history.
Read the latest report file at the start of every iteration.

## The goal

The learn pipeline's extractor (`blast/extract/`) must produce turns that match what really happened:
one turn per real user turn, carrying the user's own words, with Claude Code's side calls and harness text
kept out. Targets, measured by the audit over **all raw captures replayed through the current code**:
- **0** turns whose `user` is a side-call prompt; side calls appear only as `exchange.captured` with a kind
- **0** real turns with an empty `user` when there was a new user message (genuine continuations,
  e.g. an interrupted turn picked up again, are allowed and each must be explainable)
- **0** harness markers in `user`; mid-turn messages unwrapped to the user's text
- no real work lost or merged into a side-call step
- no regression: proxy bytes unchanged, `capture()` never raises, `capture()` p95 per call not noticeably
  worse (it runs on the agent's critical path since `992dfb5`), pipeline-consumed fields of
  `turn.extracted` keep their names and meaning (add fields, don't rename)

Harness markers (extend as you find more): `[SUGGESTION MODE`, `The user stepped away`,
`<local-command-caveat>`, `SessionStart:`, `# Environment`, `Base directory for this skill`,
`The user sent a new message while you were working`, `<system-reminder>`, `Today's date is`,
and any `user` that starts with an XML-like tag.

## Board

- Task: **"Extractor: user prompts and noise"** in project `blast`. If `blast bb ls` doesn't show it,
  declare it in iteration 1:
  `blast bb declare "Extractor: user prompts and noise" --target "Audit over all replayed raw captures meets every target in docs/prompts/fix-extractor.md" --constraint "One fix per iteration, each followed by a data spike" --constraint "Never resolve or extend; the user closes the task" --budget 8`
  and cite `t_bfe96178` / `b_d32f6acb` in its first entry. Use `BLAST_AUTHOR=claude-extractor-loop`.
- Every iteration ends with exactly one action and one decider:
  - the action is `blast bb record --kind spike` (for iterations that only analyse, too), first line = the result
    ("Side calls no longer become turns: empty user 11 -> 0 over 212 replayed turns"), the JSON audit report and full analysis saved under the project's `refs/` and cited with `--ref`, plus `--ref` to the previous iteration's entry;
  - then `blast bb decide <task> continue --summary "..."` naming the next iteration's question.
- **Never resolve the task and never extend its budget.** When the targets are met (see Done), or when the
  budget is used up, say so and stop the loop.

## Each iteration

### 1. Read the state
- `blast bb show <task> --full` and the report file of the latest spike (`blast bb ref b_...`)
- the saved JSON reports of the baseline spike and the last two spikes (`blast bb ref b_...`),
  `git log --oneline -8`, `git status`
- First iteration only, also read: `docs/design/extract-pipeline.md`; `blast/extract/turns.py`
  (`_new_messages`, `conversation_key`, `clean`, `render_new`, `TurnAssembler`), `extractor.py`, `proxy.py`,
  `apis.py`; `blast bb ref b_d32f6acb` on `t_bfe96178` (the evidence below);
  `tests/test_extract.py`, `tests/test_e2e_ltm_pipeline.py`, `tests/fake_agent.py`

### 2. Pick this iteration's step (first that applies)
1. No `blast learn audit` yet -> **build the audit and record the baseline** (see Audit).
2. No board entry with raw-evidence findings yet -> **analyse the raw captures** for structure (see Raw evidence).
3. The previous spike found a regression -> fix it.
4. The previous spike found a new issue -> fix it (reproduce it as a test first).
5. Next planned fix: **F1 side calls**, then **F2 the user prompt and noise**, then **F3 session ids**.
6. Everything planned is fixed but there's too little data to judge -> data-only spike.
7. Done (see Done).

### 3. Fix (when the step is a fix)
- Reproduce first: a minimal fixture trimmed from a raw capture (no secrets, no personal content) and a
  failing test in `tests/test_extract.py`; extend `tests/fake_agent.py` so the e2e test sends the same
  pattern (a suggestion-mode side call between two turns; a first turn with SessionStart output and
  environment context; a skill; a mid-turn message).
- Fix guidance:
  - F1: compute new messages against the conversation's **main line** by comparing message prefixes (a
    hash per message), not by count. A request that branches off the main line is a side call: publish it
    as `exchange.captured` with its kind, keep it out of turn assembly; if it is only recognisable when the
    next request arrives, hold it until then. The merge seen in `x_a665e38414a0` must become impossible.
  - F2: keep the user's typed text by content-block structure as the raw evidence shows it; strip harness
    blocks; unwrap mid-turn messages; count what was dropped (e.g. `context_chars`) so the audit can see it.
  - F3: make `session.started` / `session.ended` joinable with the turns (they carry the wrapper's id, turns
    carry Claude Code's session header id).
  - Prefer structure over phrase lists; phrases are only a backstop.
- `uv run pytest` green, then **one commit for the fix** with its tests, in the repo's commit style.

### 4. Spike: collect data and analyse (every iteration)
1. **Collect.** Raw captures: `$BLAST_HOME/bus/sessions/*/capture.jsonl` (enable with `blast wrap --log`; each capture grows every
   iteration) and `~/.agent_transcripts/session_*.jsonl` if present. List what's new since the last
   iteration, and record the list of files with their sizes in the spike. If a file listed in an earlier
   spike is gone (macOS empties `/tmp` on reboot and cleans old files), say so in the spike, compare only
   like with like, and ask the user to capture again if too little is left.
2. **Replay through the current code** into a fresh scratch home: `S=$(mktemp -d)`, then
   `uv run blast --home "$S" learn replay <all raw captures>`, then `uv run blast --home "$S" learn audit --from-start --json`.
   Raw logs are written before any parsing, so they are valid input for every version of the extractor.
3. **Live bus, read-only**: `blast learn audit --since-time <last iteration> --json` on `~/.blast`, to spot
   new patterns (new markers, new kinds of side calls) in sessions that ran older code.
4. **Measure** `capture()` time per call during the replay (p50 / p95).
5. **Read** 5 random sample turns yourself.
6. **Analyse**: compare with the previous iteration and with the baseline (their saved JSON reports). Classify each
   finding as fixed / regressed / new issue, with turn ids and the raw capture they came from.

### 5. Record on the board, then stop
Spike + decider as described under Board. End the iteration there. Don't start the next step in the same run.

### 6. Pace the next run (self-paced `/loop` only)
- After a fix or an analysis with a clear next step: run again in about a minute.
- Waiting for data (the user has to trigger a case, or the captures are too thin to judge): wait 20-30
  minutes, and say in the spike what you are waiting for.
- Done, budget used up, or a "Stop and ask" condition: end the loop (don't schedule another run).

## Audit (iteration 1)

Add `blast learn audit` (code in `blast/extract/audit.py`, CLI in `blast/cli/learn.py`):
- input: a bus `extract` channel (`--home` / `--bus`), a range (`--from-start`, `--since ID`, `--since-time`)
- output: counts per category of the evidence table below, harness-marker hits, `user` length percentiles,
  turns per conversation, side-call exchanges, merged steps (a side-call prompt plus tool calls in one turn),
  parse problems (`bad_frames`, unknown providers), N random sample turns (`turn_id`, first 200 chars of
  `user`, first 3 transcript lines); `--json`, including the git commit and a dirty flag
- it only reads and reports; it writes no files. Save its full JSON output under the selected project's
  `refs/` directory and cite that file with `--ref` in each spike; the audit report has a consistent schema across runs

Baseline: the audit on the current live bus must reproduce the table below (30 / 14 / 11 / 1 / 2 / 2). If it
doesn't, find out why before anything else. Also record the replay baseline over the raw captures.

## Raw evidence (iteration 2)

The bus keeps no raw content blocks; the raw captures do. Establish, and record on the board before
building on it:
- how a side-call request differs from a main-line request (body fields, `max_tokens`, tools, system
  prompt, metadata, the injected message), and whether it can be recognised when it arrives or only when
  the next main-line request diverges from it;
- how the typed prompt is laid out in the user message's content blocks versus hook output, context,
  skill bodies and reminders.
If the captures don't cover suggestion mode, a recap, a SessionStart hook, a skill and a mid-turn message,
say which are missing in the spike and ask the user to trigger them in this session or another
`blast wrap --log` session (it writes `$BLAST_HOME/bus/sessions/<session-id>/capture.jsonl`). Side calls can't be produced with `claude -p`.

## Evidence so far (`~/.blast/bus/extract.jsonl`, 30 `turn.extracted`)

| The turn's `user` holds | Turns | Example turn ids |
|---|---|---|
| A side-call prompt (`[SUGGESTION MODE: ...]`, "The user stepped away ... Recap ...") | 14 | `x_8187ddcba7fd`, `x_8ed9d5cff89c` |
| Nothing ("(no new user message: the agent continued on its own)") | 11 | `x_7bac32282c4e`, `x_22ee2a9a5f42` |
| Only an injected skill body ("Base directory for this skill: ...") | 1 | `x_a329702bd169` |
| The prompt (~150 chars) buried in hook output, `# Environment` and skills list, up to the 4000-char cap | 2 | `x_57d73cbe22bd`, `x_3e9c2749fa28` |
| The prompt, mostly clean | 2 | `x_bb41a27eada0`, `x_f6c96efec2c2` |

`x_a665e38414a0` merged a suggestion step with real work. Suspected causes (verify them):
1. `_new_messages` takes `messages[seen:]`. A side call is history (n) + one injected message, so
   `seen = n + 1`; the next real request is history (n) + the real prompt, also n + 1 messages, so the slice
   is empty and the prompt is skipped. All 11 empty turns directly follow a side call.
2. `clean()` strips only `system-reminder`, `local-command-stdout`, `command-name|message|args`; not
   `<local-command-caveat>`, hook output, the environment/skills block, skill bodies or the mid-turn wrapper.

## Ground rules

- The real home (`~/.blast`) is **read-only** except the board task above; replays and experiments go to
  scratch homes. Never write to long-term memory.
- The proxy stays transparent; capture never raises.
- Raw captures are private: never commit them; fixtures are minimal and scrubbed.
- One fix per iteration and per commit. Out of scope: signals, rules before the gate, look-back,
  structured steps (note ideas in the spike, don't build them).
- This session's own capture runs on the code the wrapper started with; that's fine, because only its raw
  log is used, through replay.

## Done

All targets met on the replay of all raw captures, with at least **50 replayed real turns from at least 3
sessions**, including at least one each of suggestion mode, recap, SessionStart hook, skill and mid-turn
message, and nothing unexplained in the last two spikes. Then record a final spike with the before/after
table, tell the user to start new `blast wrap` sessions to get the fixes live, and end the loop: under `/loop`,
don't schedule another run; under a Ralph loop, print `<promise>EXTRACTOR-DONE</promise>`.

## Stop and ask the user

- The raw evidence contradicts the suspected causes, or only phrase matching would work.
- A fix needs a change to pipeline-consumed `turn.extracted` fields or to the proxy's pass-through.
- `capture()` latency gets noticeably worse.
- The captures lack a needed case that only the user can trigger.
- The task's budget is used up before Done.
