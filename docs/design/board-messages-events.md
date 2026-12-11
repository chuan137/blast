# Board: messages and events in one log

**[DONE]**

代码依据：[blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/settings.py](../../blast/core/settings.py)。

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

**[DONE]**

One file per task, `projects/<id>/tasks/t<n>/board.jsonl`, append-only, one lock per task, file order = the task's order (projects.md §3).
Every record has a `kind`:

| kind    | what                                       | id series      |
|---------|--------------------------------------------|----------------|
| `msg`   | something an agent or person said/decided  | `t1.1, t1.2 …` (no gaps) |
| `event` | runtime bookkeeping and task metadata      | `t1#1, t1#2 …` |

Both series are per task and independent. The id field is `id` (replaces `entry_id`).

### Messages (`kind: "msg"`)

**[DONE]**

REPORT, BLOCKED, YIELD, HUMAN_REPLY, CHECKPOINT, RESOLVE_TASK (carries the `outcome` and the conclusion; Task state and settings below), and the
work-item messages ITEM, DROP, RETRY, WAKE, DELEGATE and PROGRESS (the set is `MESSAGE_ACTIONS` in `blast/core/common.py`).

Each director instruction and autonomous wake writes one top-level `ITEM` with a role-scoped key such as
`planner@3`. The user instruction itself is the Markdown `input_prompt`, with attribution in `author`
and `why = {kind: "message", fresh, via?, reply_to?, side?}`. A structured close uses `side: "close"`.
The ITEM id is the message id returned by the API and recorded in the run's `work.from`. Worker replies,
comments and discussions still use `HUMAN_REPLY`. Historical singleton director `HUMAN_REPLY` and
`WAKE` records replay in place.

An autonomous turn records its context under `why` including `basis_id`, blocked items, dead ends,
challenges and guide requests where applicable. A mandatory budget turn has `final: true`. The task
write lock protects number allocation, duplicate basis detection, admission and closure. An obsolete
proposal writes nothing. See [the queue and close rules](interactive-planner.md).

`why.kind` is `start`, `drained`, `stuck` or `over_budget`, and `guidance` for worker guide requests, from
`on_idle`; `route_stop` from `on_route_stop` (a branch stopped while the task still runs, `basis_id` the
stop's record); or `thread_reply` (with `scope`: the thread root's key) when a person replies on a `role: None`
thread root of a directed task, so the director's answer and the steps it adds with that `parent` stay in
the thread. A `role: None` thread root stays open across such stops, closes only once a child chose
`next: "done"` and no stop is left unrouted, and reopens when a new non-staged child is added under it
([branch-routing-and-waterfall.md](branch-routing-and-waterfall.md#subthread-lifecycle)).
The turn-based kinds (PROPOSE, SPIKE_RESULT, CRITIQUE, DECIDER_CHECK, COMPACT_SUMMARY), the
ASK / APPROVE / RESOLVE / HOLD / RELEASE records and the TASK_SETTINGS and HARNESS_STEP events are
not written and not read: `new_record` refuses them and no reader folds them.
Required: `id`, `task`, `kind`, `action`, `author`, `timestamp`. Messages that carry an outcome or note (`REPORT`, `RESOLVE_TASK`, `BLOCKED`, `HUMAN_REPLY`, `DROP`, `CHECKPOINT`, `YIELD`) carry a structured `summary: {"title": str, "points": List[str]}` (`title` required single-line headline; `points` optional list of bullet points, default `[]`). `ITEM` carries `input_prompt`, optional `input_form`, `output_form` and `refs`, plus optional top-level `why` on director items (no `payload`). The [typed reference contract](projects.md#typed-refs) applies to these records. Links (`TASK_UPDATED.changes.links`) remain task-to-task scheduling edges (`{"type": "blocks"|..., "task": id}`).

### Events (`kind: "event"`)

**[DONE]**

| action          | meaning |
|-----------------|---------|
| `TASK_CREATED`  | replaces DECLARE_TASK: `title`, `goal`, `constraints`, `tags`, `author`, and a copy of the starting settings (`run`, `max_cost_usd`, ...); optional `summary` (`{"title", "points"}`), `refs`, `metadata` |
| `TASK_UPDATED`  | a change: `changes` = `{field: new value}` over `title`, `goal`, `constraints`, `tags`, or a copy of a settings change (`run` and the knobs); optional `reason` |
| `AGENT_STARTED` | runner started a process (`role`, `pid`, `cwd`, `session_id`, ...) |
| `AGENT_FINISHED`| runner process ended (`started` = event id of its AGENT_STARTED, `outcome`) |
| `ITEM_UPDATED`  | where a work item is now: `item`, `changes` = {field: new value, `null` clears}, `author`, optional `cause` = the record that caused it ([item-state.md](item-state.md)). Not shown in the thread or by `bb show --all` |

Required: `id`, `task`, `kind`, `action`, `timestamp`; per-action fields validated on write
(`blast.core.common.new_record`, which also refuses a message written as an event and the
other way round). Runtime events are rendered from their fields. A task declaration can also carry an optional `summary`
(`blast.core.event_text`).

`AGENT_FINISHED` carries only what the run's end adds (`outcome`, `cost_usd`, `data`): it does not
repeat its AGENT_STARTED's `role`, nor `author` / `session_id` unless they changed during the run.

Each fact is written once. Every board reader goes through `blast.core.iter_board_records`,
which puts the left-out fields back (a message's `summary`, a finish's `role` / `author` /
`session_id` from its start), so the engine, the dashboard API and `bb` see every record whole.
Writers write through `compact_record`.

### Task state and settings

**[DONE]**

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

**[DONE]**

- Events may reference messages; messages never
  reference events.
- A task's declaration (`title`, `goal`, `constraints`, `tags`) is derived by replaying
  `TASK_CREATED` and `TASK_UPDATED`. How it runs (`run` and the knobs) is read from
  `settings.json`, never from the board (Task state and settings above).
- Consumers choose the record kind their projection needs. Prompt assembly reads ordered entries, including run events for observation cursors.
- `bb show` prints messages only; `bb show --all` interleaves events (`TASK_CREATED`, `TASK_UPDATED`, `AGENT_STARTED`, `AGENT_FINISHED`).
- Dashboard: message cards from msgs; runs/steps panels from events.
- Ref files are named after message ids (`refs/t1/t1.3-handoff.md`, stored at `tasks/t1/refs/t1.3-handoff.md`).

## Implementation decisions

**[DONE]**

Message and event counters advance independently within a task. The creation event is `tN#1` and the first message is `tN.1`. Run pairing uses `AGENT_FINISHED.started`. Item state and attempts are projected from the folded item patches. See [item-state.md](item-state.md#item_updated).

## Out of scope

Migration code in `blast/` (a cutover archives the old home and converts carried tasks with a
one-off script, [projects.md](projects.md) §4.11), renaming the file.
