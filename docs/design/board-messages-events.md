# Board: messages and events in one log

Status: accepted 2026-11-07. The code reads only the current shapes; boards of an earlier generation are archived, and a task carried across is converted once ([projects.md](projects.md) §4.11).

## Problem

A task's `board.jsonl` mixes what agents and people *say* (REPORT, ...) with runtime
bookkeeping (AGENT_STARTED/FINISHED, STEP_START) and task metadata changes (TAG_TASK,
EXTEND_BUDGET). All share one id counter, so `bb show` (which hides bookkeeping) shows
gaps (t1.2, t1.4, t1.6 ...), STEP_START prints as an empty message, and readers filter
by hard-coded action lists (`RUN_ACTIONS` in engine.py and dashboard.py).

Whether a task runs was decided by two fields: `status` on the board (`EXPLORING` or a closing)
and `run` in `settings.json`. They contradicted each other: a task closed `BUDGET_LIMITED` still
said `run: running`, `set --run running` changed nothing, and no command could reopen it.

## Design

One file per task, `projects/<id>/tasks/t<n>/board.jsonl`, append-only, one lock per task, file order = the task's order (projects.md §3).
Every record has a `kind`:

| kind    | what                                       | id series      |
|---------|--------------------------------------------|----------------|
| `msg`   | something an agent or person said/decided  | `t1.1, t1.2 …` (no gaps) |
| `event` | runtime bookkeeping and task metadata      | `t1#1, t1#2 …` |

Both series are per task and independent. The id field is `id` (replaces `entry_id`).

### Messages (`kind: "msg"`)

REPORT, BLOCKED, YIELD, HUMAN_REPLY, CHECKPOINT, RESOLVE_TASK (carries the `outcome` and the conclusion; Task state and settings below), and the
work-item messages ITEM, DROP, RETRY, WAKE (the set is `MESSAGE_ACTIONS` in `blast/core/common.py`).

`WAKE` is the harness's turn for the task's director: `item` is the director's key (`planner` or `chair`),
`author` is `blast`, `why` is `{kind, blocked, dead_ends, challenged, basis_id}`, `final` is true for an
over-budget closing turn, and the `summary` names the reason. A person's counterpart is `HUMAN_REPLY` on the
same item (`blast bb msg`, `POST /api/tasks/message`). Both write the director's ITEM first when the task has
none yet, in the same locked write, and both reopen it to `ready`. A `WAKE` whose `basis_id` the director's
last `WAKE` already has writes nothing. `why.kind` is `start`, `drained`, `stuck` or `over_budget` from
`on_idle`; `route_stop` from `on_route_stop` (a branch stopped while the task still runs, `basis_id` the
stop's record); or `thread_reply` (with `scope`: the thread root's key) when a person replies on a `role: None`
thread root of a directed task, so the director's answer and the steps it adds with that `parent` stay in
the thread. A `role: None` thread root stays open across such stops, closes only once a child chose
`next: "done"` and no stop is left unrouted, and reopens when a new non-staged child is added under it
([interactive-planner.md](interactive-planner.md) §3.3).
The turn-based kinds (PROPOSE, SPIKE_RESULT, CRITIQUE, DECIDER_CHECK, COMPACT_SUMMARY), the
ASK / APPROVE / RESOLVE / HOLD / RELEASE records and the TASK_SETTINGS and HARNESS_STEP events are
not written and not read: `new_record` refuses them and no reader folds them.
Required: `id`, `task`, `kind`, `action`, `author`, `timestamp`. Messages that carry an outcome or note (`REPORT`, `RESOLVE_TASK`, `BLOCKED`, `REPLY`, `DROP`, `CHECKPOINT`, `YIELD`) carry a structured `summary: {"title": str, "points": List[str]}` (`title` required single-line headline; `points` optional list of bullet points, default `[]`). `ITEM` carries the same top-level declaration fields as `TASK_CREATED` (`title`, `goal`, `constraints`, optional `refs`), plus optional top-level `why` on director items (no `payload`). `refs` on `TASK_CREATED`, `ITEM`, and message records is a list of typed objects `{"type": "file"|"task"|"record"|"memory"|"pr"|"commit"|"url", "value": str}` with optional `"relation"` (e.g. `"spec"`, `"follow-up"`). Links (`TASK_UPDATED.changes.links`) remain task-to-task scheduling edges (`{"type": "blocks"|..., "task": id}`).

### Events (`kind: "event"`)

| action          | meaning |
|-----------------|---------|
| `TASK_CREATED`  | replaces DECLARE_TASK: `title`, `goal`, `constraints`, `tags`, `author`, and a copy of the starting settings (`run`, `max_cost_usd`, ...); optional `summary` (`{"title", "points"}`), `refs`, `metadata` |
| `TASK_UPDATED`  | a change: `changes` = `{field: new value}` over `title`, `goal`, `constraints`, `tags`, or a copy of a settings change (`run` and the knobs); optional `reason` |
| `AGENT_STARTED` | runner started a process (`role`, `pid`, `cwd`, `session_id`, ...) |
| `AGENT_FINISHED`| runner process ended (`started` = event id of its AGENT_STARTED, `outcome`) |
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

### Task state and settings

A task is in exactly one state, `run`, kept in its `settings.json` beside the board
(`projects/<id>/tasks/t<n>/settings.json`, `core/settings.py`):

| `run` | meaning | entered by |
|---|---|---|
| `draft` | declared; nothing starts yet (`idle` in legacy files reads as `draft`) | `bb declare` (default); a person's `set --run draft` |
| `running` | the scheduler starts ready items, comment turns, and pending director turns | `bb declare --running` (alias `--auto`); `bb add --new ... --running`; messaging a draft (`bb msg`); `set --run running` |
| `paused` | nothing new starts; runs in flight finish | a person's `set --run paused` |
| `closed` | the task has ended; nothing new starts; runs in flight finish | `RESOLVE_TASK`, and nothing else |

`run` is the only lifecycle axis: there is no `auto` setting (removed in `t66`; `clean_settings` ignores a
legacy `auto` key on disk). A `running` task with no `flow` and a `director` other than `"none"` is
**directed** (`is_directed_task`): its director is on duty, so `on_idle` wakes it when the task starts, drains
or is stuck, and `on_route_stop` wakes it when one branch stops (a blocked step, a failed review, a dead end,
or a reactive `next: null`) while other items still run. `director: "none"` (written by `bb add --new`, or
`blast set --director none`) means a person directs the task: it runs ready items and `next` chains, then
waits. A person's message puts the planner back on duty. A task is never closed behind a person's back.

While `run` is `closed`, the file also holds `outcome` (`RESOLVED`, `ABANDONED` or
`BUDGET_LIMITED`): how the task ended. A closed task's file reads, for example,
`{"run": "closed", "outcome": "BUDGET_LIMITED", "max_cost_usd": 70.0, "director": "planner"}`.
The same file holds the knobs: `max_cost_usd`, `max_attempts`, `director`, `models`.

- **The file is the truth; the board keeps the history.** Every write to `settings.json` is
  copied onto the board record that caused it: `TASK_CREATED` for the settings a task starts with,
  `TASK_UPDATED.changes` for a person's change (with its `reason`), `RESOLVE_TASK` for a closing.
  The thread renders these copies. Nothing reads them back: the scheduler, gates, CLI and
  dashboard read the file. The file and the record are written under the same `LOCK_EX`, record
  first. A crash between the two leaves the file unchanged, so the task is as before, and the
  thread holds one line too many.
- **The outcome goes with `closed`.** The file holds `outcome` exactly while `run` is `closed`:
  closing writes both, and leaving `closed` removes it in the same write. Its copy is on the
  `RESOLVE_TASK`, with the summary; readers take only the conclusion's text from the last
  `RESOLVE_TASK`. A `blocks` link is cleared only by a blocker whose file says `closed` with
  outcome `RESOLVED`.
- **One way in, one way out.** Only `RESOLVE_TASK` enters `closed`, so a closing always has an
  outcome and a summary. `set --run closed` is refused, and so is a `RESOLVE_TASK` on a closed
  task. Only a person leaves `closed`, with `set --run running|paused|draft` or the dashboard's
  Resume: the same change that resumes a paused task.
- **Readers ask the file only.** "Open" means `run != "closed"`; the scheduler starts work only when
  `run == "running"`, and `on_idle` / `on_route_stop` wake the director by themselves only when the task is directed (`director != "none"`, no `flow`). `/api/state` gives each task `run` and `outcome` (`null` unless closed).
  `bb ls`, `bb show` and the dashboard label a closed task the same way: `closed · <OUTCOME>`.
- **Removed:** the task field `status`, the value `EXPLORING`, `changes.status` on `TASK_UPDATED`,
  the reopening branch of the fold, the `auto` setting (the dashboard's `▶ Auto` / `⏸ Pause auto`, `blast set --auto`, the one-shot `start_wake`), and the turn budget
  (`budget_max_turns`), whose turn-based tasks are gone.

### Rules

- Events may reference messages; messages never
  reference events.
- A task's declaration (`title`, `goal`, `constraints`, `tags`) is derived by replaying
  `TASK_CREATED` and `TASK_UPDATED`. How it runs (`run` and the knobs) is read from
  `settings.json`, never from the board (Task state and settings above).
- Turn accounting, agent prompts, `bb show`, and anything "the board says" read only
  `kind == "msg"`. Filters key on `kind`, never on action lists.
- `bb show` prints messages only; `bb show --all` interleaves events (`TASK_CREATED`, `TASK_UPDATED`, `AGENT_STARTED`, `AGENT_FINISHED`).
- Dashboard: message cards from msgs; runs/steps panels from events.
- Ref files are named after message ids (`refs/t1/t1.3-handoff.md`, stored at `tasks/t1/refs/t1.3-handoff.md`).

## Implementation decisions

Choices made while implementing, beyond the design above:

- **Replayed task.** A replayed task keeps `entries` (all its records, messages and events,
  in board order: run pairing and plan state need the order), plus `messages` and `events`
  split by kind. Turn accounting, the stagnation rule and `get_task_turn_context` read
  `messages`. The board-wide `state["entries"]` maps every record id to its record.
- **Numbers.** Every task is numbered when it is created (tN, or `number` in TASK_CREATED for
  a hand-written id), so the NUMBER_TASKS alias record, `b_<8hex>` ids, `blast bb number`, and the positional
  `tN.k` fallback are gone.
  Hand-written ids may not contain `#`. `declare_task` returns the TASK_CREATED id (`tN#1`);
  a task's first message is `tN.1`.
- **Reading of earlier shapes removed.** The topic-era alias map (`upgrade_board_record`), the folding of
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

Migration code in `blast/` (a cutover archives the old home and converts carried tasks with a
one-off script, [projects.md](projects.md) §4.11), renaming the file.
