# Item state on the board: write it, don't reconstruct it

**[PARTIAL]**（状态机已实现，独立的 bb doctor 诊断入口仍属设想。）

代码依据：[blast/core/items.py](../../blast/core/items.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py)。

Status: implemented. The Python readers consume the stored fold; the transition table's guard is on;
the dashboard JS reads `state`, `attempts`, `turns`, `cost_usd` and `resolved` from the API instead of
inferring them, and only groups records into the thread for display. Every item of every board has its
state from its first record: the fold uses stored patches. For older patches missing `yielding`, replay reconstructs that field from its cause. Builds on [board-messages-events.md](board-messages-events.md),
[work-items.md](work-items.md), [item-threads.md](item-threads.md) and
[question-thread-plan.md](question-thread-plan.md).

> **状态说明（t111）**：role 字段委派引入的 `delegating` / `handoff` / `rounds` / `delegated_for` 字段尚未写入本文，见 [form-role-fields.md](form-role-fields.md)；yield 的目标受 `yields_to` 限制。

## Problem

Before this design, a task's `board.jsonl` recorded what was *said* (ITEM, HUMAN_REPLY, REPORT, BLOCKED,
RETRY, DROP) and when runs started and ended, but never where an item *is*. Every fact about an item's
state was inferred again by every reader, from the order of those records:

| Fact | How it was worked out |
|---|---|
| state (done / blocked / waiting / ready ...) | `_Board.state` in `core/items.py`: the last REPORT after the last acting reply, unless a reply is queued on a run that was open when it was written; the last BLOCKED after the last RETRY and the last reply and the last comment (for a `human` item); ... |
| attempts | `attempts_for_item` (harness/runs.py): AGENT_STARTED since the last non-comment RETRY, without reply turns and billing failures |
| the reply the next run must read | `open_reply` / `_settled` / `_queued`: ~80 lines of window scans |
| resolved, and by which message | inferred from the plain HUMAN_REPLY that closed a `human` item |
| cost of an item | summed in JS from the item's AGENT_FINISHED records (`models.js`) |
| the session to resume | the last run's `session_id`, read from the runs |

The same inference exists twice: in Python (`core/items.py` ~860 lines, `harness/runs.py`,
`harness/admit.py`, `dashboard.py`) and again in JS (`lib/thread.js`, `lib/models.js`,
`lib/board.js`, ~1,600 lines). Each new feature (comment turns, open replies, Resolve, queued
replies) has added ordering rules on both sides, and the recent bugs come from them: a comment
turn counted as an attempt, a question drawn twice, "resolved" judged against the wrong message, an
item dated by the wrong record.

## Goal

- An item's current state is **stored on the board**, written by whoever changes it, at the
  moment it changes, in the same locked append as the message that caused it.
- Reading an item is a **merge**: its ITEM plus its patches, last value wins. One Python
  function; `bb`, the scheduler, the gates and the dashboard API all use it.
- The dashboard **renders** state; it does not infer it.
- The board stays **append-only**. History is kept: every change is a record with a time.

Not goals: a mutable store (SQLite or a state file next to the log), changing what messages
carry, or changing the thread UI.

## Model

**[DONE]**

Two kinds of record, each doing one job:

- **Conversation** (unchanged): ITEM, HUMAN_REPLY, REPORT, BLOCKED, RETRY, DROP, YIELD,
  AGENT_STARTED / AGENT_FINISHED. What someone said or did. The thread shows these.
- **Item state** (new): `ITEM_UPDATED` events. Where the item is now. The thread does not show
  them; they are what `state`, `attempts`, `cost`, "waits for you" and the composer's buttons
  read.

A state patch never carries text. It points at the conversation by id (`result: "t2.10"`,
`resolved.via: "t2.12"`), so a reader that wants the words follows the id.

### `ITEM_UPDATED`

**[DONE]**

An event (`kind: "event"`, id `tN#k`). Required: `item`, `changes` (non-empty), `author`.
Optional: `cause`, the id of the record that caused the change (in the same append). `author` and
`timestamp` are the cause's.

```json
{"id": "t2#7", "kind": "event", "action": "ITEM_UPDATED", "task": "t2", "item": "runner-git",
 "author": "claude-implementer", "cause": "t2.10",
 "changes": {"state": "done", "result": "t2.10"}, "timestamp": 1794839677.8}
```

`changes` holds only the fields that changed. A field set to `null` is cleared.

One patch has no `cause`: a person's tick on a `human` checklist (`check_human_item`,
[buddy-ui.md](buddy-ui.md) §3.1) writes `form_values` with no message behind it. Replaying the
table applies these cause-less patches as they are.

A to-do list that grows (`upsert_human_todos`) appends an ITEM of the same key marked `revises`,
which replaces the form declaration (`input_form` and `output_form`, historically `form`) and preserves the prompt and saved progress.

Patches are not part of a task's record stream: `_load_blackboard` puts them in the task's
`patches`, not in `entries` / `events`, and the dashboard's replay leaves them out of the `events`
it sends. So `bb show --all`, the thread, the timeline and every reader of `entries` are unchanged.
They do take event numbers: the events after an item write are numbered past its patches.

<a id="stored-fields"></a>

### Item fields

**[DONE]**

| Field | Values | Set by |
|---|---|---|
| `state` | `staged` · `open` · `running` · `blocked` · `done` · `dropped` | every transition below |
| `attempts` | int: runs that count toward `max_attempts` since the last RETRY | start of a counting run (+1); its finish with a billing failure (-1); RETRY (0) |
| `turns` | int: every run of the item, reply and comment turns included | run start (+1) |
| `cost_usd` | float: what the item's runs cost so far | run finish (+ the run's cost) |
| `session` | the session the next resume uses | run start (the run's, null without one) / finish; a `fresh` reply clears it |
| `run` | AGENT_STARTED id of the open run (comment turns aside), or null | run start; run finish (null) |
| `reply` | the reply the next run must read (`open_reply` today), or null | an acting reply; the next REPORT or BLOCKED of the item (null), unless the reply is queued on the run that wrote it |
| `queued` | true when `reply` was written while `run` was open | the reply; the finish of the run it was queued on (false) |
| `result` | the REPORT that stands, or null | REPORT (not the one of a run a reply is queued on); a follow-up reply (null) |
| `block` | the BLOCKED that blocks the item, or null | BLOCKED (as `result`); RETRY or an acting reply (null); on a `human` item also a comment |
| `resolved` | `{by, how, via}`: who closed a `human` item with a plain reply (`how: answered`), and the record | the plain (not `open`) reply on a `human` item |
| `comment` | the last comment (a person's `open` reply) of the present wait, or null | a comment; the REPORT of an agent's item (null: a new wait) |
| `comment_seen` | the last comment a comment turn has answered | comment turn start: `comment`; REPORT, a comment RETRY, any RETRY of a `human` item (null) |
| `comment_run` | AGENT_STARTED id of the open comment turn, or null | comment turn start; its finish (null) |
| `comment_failed` | the failed comment turn's AGENT_FINISHED id, or null | a comment turn that fails; one that ends ok, a comment RETRY (null) |
| `yields` | int: YIELDs of the item (a director's turn budget) | YIELD (+1). Legacy WAKE and the finish of a run a director's reply is queued on (null) |
| `yielding` | the YIELD no run has resumed from yet, or null | YIELD; the next non-comment run start, a REPORT or BLOCKED not of a run a reply is queued on, WAKE, DROP (null) |

`state` is one function of the other fields (`items.stored_state`), first match wins: `done` (`result`; a
`human` item: `result` or `resolved`), `dropped`, `staged`, `blocked` (`block`), `running` (`run`), `open`.
So `done` and `blocked` hold while the run that wrote them is still open.

`attempts` counts at the start, not the finish: the count includes the open run, and a RETRY
written while a run is still open must leave it at 0. A reply turn (`work.reply`), the resume of an
item that yielded and a comment turn never count.

`yielding` replaces the record-order scans of `yield_return` and `hooks._yielded`: an item resumes
from a yield when `yielding` is set and `run` is null (`yield_return` then hands it
`branch_returns`); a run is yielding when `yielding` is set while `run` is open. The finish of a run
leaves it set: the item waits for its children to settle. A director's queued reply resets
`yields` / `wake` / `final` at that finish but keeps `yielding`. A director with such a pending message
is ready at once, even while its yielded children (say an open approval card) are unsettled; that turn
is a reply turn with no yield return. When the children are settled the turn carries both inputs
(item-threads.md, Continuation turns). A patch written
before the field existed gets it from its cause when folded (`items._legacy_yielding`).

A comment turn is due when the item waits for a person (`items.waits_how`: an open `human` item) and `comment` differs from `comment_seen`: the cursor of
question-thread-plan.md, stored instead of found. A failed turn leaves `comment_seen` at its
comment, so it is not run again until a comment RETRY clears it; `comment_failed` is for the page.

What stays **derived** at read time, because it depends on other items or on the task and not
on this item's history: `ready` vs `waiting` (an `open` item whose `after` items are all `done`,
whose task is not held), "waits for you" (an open `human` item whose dependencies are done), and the task's
`idle` / `why_idle`. These are one-line checks over stored fields, with no ordering rules.

The dashboard's `state` / `waits_for`: an open `human` item reads as `waiting` with `waits_for: answer`,
and `open` reads as `ready` or `waiting`. The API's item carries `attempts`, `turns` and `cost_usd`.

### Transitions

**[DONE]**

One table, owned by `core/items.py` (`next_state(item, event) -> changes`), used by every
write path. A write that the table refuses raises `ItemRejected`, as the guards do today.

| Event | From | Changes |
|---|---|---|
| ITEM (add) | – | `state: open` (`staged` for a staged item), counters 0 |
| run start (item turn) | `open` | `state: running`, `run`, `session`, `turns+1`, `attempts+1`, `yielding: null` |
| YIELD | `open`, `running` | `yields+1`, `yielding` |
| run start (reply turn, resume after a yield) | the same | as above without `attempts+1` |
| run start (comment turn) | the same | `comment_run`, `comment_seen`, `turns+1`; state unchanged |
| run finish | any | `run: null`, `queued: false`, `cost_usd+`, `session`; `attempts-1` after a billing failure; `state` leaves `running`: `open` (the restart gate decides). A REPORT or BLOCKED of the run has moved it already |
| comment turn finish | any | `comment_run: null`, `cost_usd+`, `comment_failed` (the finish when it failed, else null) |
| REPORT | any but `done`, `dropped` | `result`, `reply: null`, `yielding: null`, `comment` / `comment_seen: null`; `state: done` |
| REPORT, BLOCKED of the run a reply is queued on | `running` | nothing |
| BLOCKED (gate, harness, reject) | any but `done`, `dropped`, `blocked` | `state: blocked`, `block`, `reply: null`, `yielding: null` |
| reply | `blocked` | `state: open`, `block: null`, `reply` |
| reply | `running` | `reply`, `queued: true` |
| reply | `done` | `state: open`, `result: null`, `reply` (follow-up) |
| reply | `open` | `reply` (more brief) |
| reply, `fresh` | as above | also `session: null` |
| reply without `open` (`blast bb report`) | `human` item | `state: done`, `reply`, `resolved` (`answered`) |
| reply (`open`, a comment) | any but `dropped`, a done `human` item | `comment`; on a blocked `human` item also `state: open`, `block: null` |
| reply (`reject`) | a `human` item | nothing: the BLOCKED written with it moves the item |
| RETRY | `blocked` | `state: open`, `block: null`, `attempts: 0`; `reply` stays; a `human` item: `comment_seen: null` |
| RETRY (`comment`) | waits for a person, no comment turn running | `comment_seen: null`, `comment_failed: null` |
| WAKE (legacy singleton only) | any | `result` / `reply` / `yields` / `yielding: null`, `attempts: 0`, `wake`, `final` |
| DROP | any but `done`, `dropped` | `state: dropped`, `yielding: null`; nothing moves it afterwards |
| run dropped / dead (scheduler) | `running` | as run finish with outcome `dropped` |

The From column is what `next_state` refuses (ItemRejected) and what the write paths' guards
refuse today. `start_run` and `finish_run` check nothing today, so a run event is applied from any
state (`guard=False`).

Every row is a decision someone already makes in today's code. The difference is that it is
written down once, at that point, instead of being re-derived from the record order.

## Writing

**[DONE]**

All item writes go through `Blackboard._write_items` under LOCK_EX (block, reply, retry, drop,
report, add) or through `claim_run` / `start_run` / `finish_run`. The patch is
written in those three places, not in each method:

```python
patches = self._set_item(state, task, entry, started=None)
```

`_set_item` runs the transition table against the folded item for every item the record moves
(`items.item_changes`: an ITEM's key, each key of a DROP, a message's or run's `item`), makes one
`ITEM_UPDATED` per item with the record as `cause`, and folds it into `state` so later records of
the same write see it. `_write_items` appends each message `build` returns followed by its
patches; `_commit_run` does the same for AGENT_STARTED / AGENT_FINISHED. Message and patches go to
disk in one `write_locked_many` call, so a crash cannot leave one without the other (short of a
torn last line, which replay already skips; see *Consistency*).

The table's guard (`_refuse`) refuses what the table has no row for, as `ItemRejected`; `_set_item` applies
a record that is already on the board without it (`guard=False`).

A record that moves nothing gets no patch (a rejecting reply, the REPORT of a run a reply is queued
on). An item whose own ITEM patch is missing (a torn batch) gets none either.

Write paths covered:

- `core/blackboard.py`: `add_items`, `drop_items`, `retry_item`,
  `retry_comment_turn`, `reply_task`, `block_item`, `report_item` (its REPORT, DROP,
  RETRYs and ITEMs each get theirs), `claim_run`, `start_run`, `finish_run`.
- Their callers need no change: `agents/runner.py`, `agents/runs.py`, `harness/scheduler.py`
  (restarts exhausted → `block_item`; dead run → `finish_run(DROPPED)`), the CLI and the server's
  item actions. `dashboard._append_action` writes task records only (TASK_UPDATED, RESOLVE_TASK),
  never an item's, so it stays as it is.

## Reading

**[DONE]**

`items.fold(entries) -> {key: ItemFields}`: ITEM fields, then each `ITEM_UPDATED.changes` merged
in board order (`null` clears, unknown fields are kept).
`ItemFields` is a plain dict: `ItemState` is today's name for the derived state. For a loaded task
it is `fold(task["entries"] + task["patches"])` (`items.folded`). The readers consume it; the
record-order derivation it replaced is deleted.

- `get_blackboard_state` and `dashboard.cached_fold` attach the folded items to each task.
- The gates read `item.attempts`, `item.reply`, `item.state` instead of scanning entries.
- `open_reply` keeps building the run's prompt (the reply text, earlier replies, the thread's
  comments), but starts from `item.reply` instead of finding it.
- The dashboard API returns the folded fields; `thread.js` / `models.js` stop computing
  attempts, cost and state, and only group records into the thread for display.

## Consistency

**[DONE]**

- **One writer per transition, under the lock.** The stored state cannot race: every write
  reads the folded state and appends its patch while holding LOCK_EX.
- **Torn last line.** If a crash tears the batch's last line, replay skips it. Patches go
  *after* their message in the batch, so the worst case is a message without its patch.
  Replay detects that and logs a warning on every load (`items.unpatched`): it applies the table to
  each record of an item that has stored state and reports those that move the item while no patch
  names them as `cause`. "A message with `item` and no patch" is not enough, since some records
  move nothing. `unpatched` returns the missing `changes`, which is what `blast bb doctor` would write.
- **A running item whose process died.** Unchanged: the scheduler already finds dead runs and
  writes `finish_run(DROPPED)`, which now also writes the patch.
- **Patches vs the table.** `tests/shadow.py` replays the transition table (`items.Replay`) over every
  board a test leaves behind (`tests/conftest.py`, and `tests/test_item_shadow.py`) and asserts that the
  patches the board holds are the ones the table gives, and that no record that moves an item lacks one.
- **A reply queued on a run that then ends with REPORT or BLOCKED.** `queued` ends with the run: that
  run's REPORT / BLOCKED never counts, a later one counts at once. The table's guard may refuse a record
  of this case that the write paths accepted (`shadow.queued_outcome` excuses it).

## Tests

**[DONE]**

`test_item_transitions.py` pins the transition table row by row; `test_item_shadow.py` runs random walks
through the write paths and checks the patches against the table; `tests/shadow.py` does the same on
every board any test leaves behind.

## Open questions

**[PARTIAL]**（状态名及补丁粒度已确定，bb doctor 未实现。）

The fold stores `staged`, `open`, `running`, `done`, `blocked` and `dropped`. Readiness is derived. Task run state is defined in [Board settings](board-messages-events.md#task-state-and-settings). A `bb doctor` command for repairing torn writes remains a proposal.
