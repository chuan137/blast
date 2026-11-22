# Board: messages and events in one log

Status: accepted 2026-11-07. Alpha: no backward compatibility, old boards are not migrated.

## Problem

A task's `board.jsonl` mixes what agents and people *say* (REPORT, ...) with runtime
bookkeeping (AGENT_STARTED/FINISHED, STEP_START) and task metadata changes (TAG_TASK,
EXTEND_BUDGET). All share one id counter, so `bb show` (which hides bookkeeping) shows
gaps (t1.2, t1.4, t1.6 ...), STEP_START prints as an empty message, and readers filter
by hard-coded action lists (`RUN_ACTIONS` in engine.py and dashboard.py).

## Design

One file per task, `projects/<id>/tasks/t<n>/board.jsonl`, append-only, one lock per task, file order = the task's order (projects.md §3).
Every record has a `kind`:

| kind    | what                                       | id series      |
|---------|--------------------------------------------|----------------|
| `msg`   | something an agent or person said/decided  | `t1.1, t1.2 …` (no gaps) |
| `event` | runtime bookkeeping and task metadata      | `t1#1, t1#2 …` |

Both series are per task and independent. The id field is `id` (replaces `entry_id`).

### Messages (`kind: "msg"`)

PROPOSE, SPIKE_RESULT, CRITIQUE, DECIDER_CHECK, REPORT, BLOCKED, ASK, HUMAN_REPLY, CHECKPOINT
(and COMPACT_SUMMARY, still read), RESOLVE_TASK (carries the conclusion text), and the work-item
messages ITEM, DROP, RETRY, HOLD, RELEASE, APPROVE, RESOLVE (the set is `MESSAGE_ACTIONS` in
`blast/core/common.py`).
Required: `id`, `task`, `kind`, `action`, `author`, `timestamp`. Messages that carry an outcome or note (`REPORT`, `RESOLVE_TASK`, `BLOCKED`, `REPLY`, `DROP`, `CHECKPOINT`, `YIELD`) carry a structured `summary: {"title": str, "points": List[str]}` (`title` required single-line headline; `points` optional list of bullet points, default `[]`). `ITEM` carries the same top-level declaration fields as `TASK_CREATED` (`title`, `goal`, `constraints`), plus optional top-level `why` on director items (no `payload`). Links are `{"relation", "id"}`.

### Events (`kind: "event"`)

| action          | meaning |
|-----------------|---------|
| `TASK_CREATED`  | replaces DECLARE_TASK: `title`, `goal`, `constraints`, `tags`, `budget_max_turns`, `max_cost_usd`, `author`; optional `summary` (`{"title", "points"}`), `refs`, `metadata` |
| `TASK_UPDATED`  | metadata change: `changes` = `{field: new value}` over `title`, `goal`, `constraints`, `tags`, `budget_max_turns`, `max_cost_usd`, `status`, and settings; optional `reason` |
| `TASK_SETTINGS` | task settings changed (see `EVENT_FIELDS` in `blast/core/common.py`) |
| `AGENT_STARTED` | runner started a process (`role`, `pid`, `cwd`, `session_id`, ...) |
| `AGENT_FINISHED`| runner process ended (`started` = event id of its AGENT_STARTED, `outcome`) |
| `HARNESS_STEP`  | an in-process step of a flow acted on the task (`name`, `outcome`, optional `detail`) |
| `ITEM_UPDATED`  | where a work item is now: `item`, `changes` = {field: new value, `null` clears}, `author`, optional `cause` = the record that caused it ([item-state.md](item-state.md)). Not shown in the thread or by `bb show --all` |

Required: `id`, `task`, `kind`, `action`, `timestamp`; per-action fields validated on write
(`blast.core.common.new_record`, which also refuses a message written as an event and the
other way round). Events have no `summary`: readers render them from their fields
(`blast.core.event_text`).

`AGENT_FINISHED` carries only what the run's end adds (`outcome`, `cost_usd`, `data`): it does not
repeat its AGENT_STARTED's `role`, nor `author` / `session_id` unless they changed during the run.

Each fact is written once. Every board reader goes through `blast.core.iter_board_records`,
which puts the left-out fields back (a message's `summary`, a finish's `role` / `author` /
`session_id` from its start), so the engine, the dashboard API and `bb` see every record whole.
Writers write through `compact_record`.

### Rules

- Events may reference messages; messages never
  reference events.
- Task metadata (`title`, `goal`, `constraints`, `tags`, budgets, `status`) is derived by replaying
  `TASK_CREATED`/`TASK_UPDATED` (and status transitions implied by messages). There is
  no separate metadata file.
- Turn accounting, agent prompts, `bb show`, and anything "the board says" read only
  `kind == "msg"`. Filters key on `kind`, never on action lists.
- `bb show` prints messages only; `bb show --all` interleaves events. A STEP_START event line
  renders its step/stage/role/model, never an empty text.
- Dashboard: message cards from msgs; runs/steps panels from events.
- Ref files are named after message ids (`refs/t1/t1.3-handoff.md`, stored at `tasks/t1/refs/t1.3-handoff.md`).

## Implementation decisions

Choices made while implementing, beyond the design above:

- **Task state.** A replayed task keeps `entries` (all its records, messages and events,
  in board order: run pairing and plan state need the order), plus `messages` and `events`
  split by kind. Turn accounting, the stagnation rule and `get_task_turn_context` read
  `messages`. The board-wide `state["entries"]` maps every record id to its record.
- **Reopening.** `TASK_UPDATED` with `changes.status == "EXPLORING"` reopens the task: it also
  clears a decider's STOP, the conclusion, the chosen idea and the learning ids (what
  EXTEND_BUDGET did). `blast bb extend` always writes it with the new budget.
- **Numbers.** Every task is numbered when it is created (tN, or `number` in TASK_CREATED for
  a hand-written id), so the NUMBER_TASKS alias record, `b_<8hex>` ids and the positional
  `tN.k` fallback are gone; `blast bb number` stays as a command with nothing to do.
  Hand-written ids may not contain `#`. `declare_task` returns the TASK_CREATED id (`tN#1`);
  a task's first message is `tN.1`.
- **Legacy reading removed.** The topic-era alias map (`upgrade_board_record`), the folding of
  pre-`summary` text fields in `entry_text`, REPORT/BLOCKED without `plan`, and step runs
  without a `step` tag are no longer read. `pair_runs(step_id=, plan=)` and
  `attempts_for_step` keep only runs tagged with that step and plan.
- **Retry counting.** (Superseded.) Retries are now per item, capped by `max_attempts`; there is
  no `is_progress` any more.
- **Renames in the API.** `plan_entry_id` parameters are `plan_id`; `finish_run(task, started,
  ...)`; run summaries say `started`; an AGENT_STARTED's `work` names its message as `work.id`.
  `record_turn`, `decide_turn` and `resolve_task` no longer take a caller-fixed id.
- **`bb show --all`** interleaves events with the messages after the latest checkpoint
  (`--last N` then counts both); with `--json` the events appear in `subsequent_entries`.
- **Dashboard.** `replay_blackboard` gives each task `turns` (messages, the cards) and `events`;
  every record carries `seq`, its line in the file, and the page merges both by `seq`
  (`timelineOf`) to draw task updates and step starts as one-line rows. Runs still come from
  the AGENT_* events. The dashboard's own writes (extend, resolve) go through `new_record`.

## Out of scope

Migration of existing boards (alpha: delete old `~/.blast` project boards), a metadata
cache file, renaming the file.
