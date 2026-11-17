# Item state on the board: write it, don't reconstruct it

Status: all four phases are implemented; the whole suite is green, integration tests included. The
Python readers consume the stored fold; the transition table's guard is on; the dashboard JS reads
`state`, `attempts`, `turns`, `cost_usd`, `ask` and `resolved` from the API instead of inferring
them, and only groups records into the thread for display. The old record-order derivation is kept
only as the migration oracle (see *Phases*, phase 3, and *Consistency*). The three
`test_dashboard_dom.py` tests the design flagged as stale were rewritten onto the current component
APIs: the audit panel now tests `Audit({task, onConfig})`, the composer's `session` is asserted as
a tool button (not a `.cmp-btn`), the `page.mjs` golden was regenerated to the stored-state
rendering (an item with an open run now reads `running`/"Working", a question with a comment shows
a "N comments" link), and the removed "Reply in thread" hover flow was rewritten to reply through
the thread link. Builds on [board-messages-events.md](board-messages-events.md),
[work-items.md](work-items.md), [item-threads.md](item-threads.md) and
[question-thread-plan.md](question-thread-plan.md).

## Problem

blackboard.jsonl records what was *said* (ITEM, ASK, HUMAN_REPLY, REPORT, BLOCKED, RETRY,
APPROVE, DROP) and when runs started and ended. It never records where an item *is*. Every
fact about an item's state is inferred again by every reader, from the order of those records:

| Fact | How it is worked out today |
|---|---|
| state (done / blocked / waiting / ready ...) | `_Board.state` in `core/items.py`: the last REPORT after the last acting reply, unless a reply is queued on a run that was open when it was written; the last BLOCKED after the last RETRY and the last reply and the last comment (for a `human` item); ... |
| asked, and the open question | `is_asked`: the last ASK with no acting reply, APPROVE or non-comment RETRY after it |
| attempts | `attempts_for_item` (harness/runs.py): AGENT_STARTED since the last non-comment RETRY, without reply turns and billing failures |
| the reply the next run must read | `open_reply` / `_settled` / `_queued`: ~80 lines of window scans |
| resolved, and by which message | inferred from HUMAN_REPLY `resolve` / RESOLVE / APPROVE after the last ASK |
| cost of an item | summed in JS from the item's AGENT_FINISHED records (`models.js`) |
| the session to resume | the last run's `session_id`, read from the runs |

The same inference exists twice: in Python (`core/items.py` ~860 lines, `harness/runs.py`,
`harness/admit.py`, `dashboard.py`) and again in JS (`lib/thread.js`, `lib/models.js`,
`lib/board.js`, ~1,600 lines). Each new feature (comment turns, open replies, Resolve, queued
replies) has added ordering rules on both sides, and the recent bugs come from them: a comment
turn counted as an attempt, an ASK drawn twice, "resolved" judged against the wrong message, an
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

Two kinds of record, each doing one job:

- **Conversation** (unchanged): ITEM, ASK, HUMAN_REPLY, REPORT, BLOCKED, RETRY, APPROVE, RESOLVE,
  DROP, AGENT_STARTED / AGENT_FINISHED. What someone said or did. The thread shows these.
- **Item state** (new): `ITEM_UPDATED` events. Where the item is now. The thread does not show
  them; they are what `state`, `attempts`, `cost`, "waits for you" and the composer's buttons
  read.

A state patch never carries text. It points at the conversation by id (`ask: "t2.10"`,
`resolved.via: "t2.12"`), so a reader that wants the words follows the id.

### `ITEM_UPDATED`

An event (`kind: "event"`, id `tN#k`). Required: `item`, `changes` (non-empty), `author`.
Optional: `cause`, the id of the record that caused the change (in the same append). `author` and
`timestamp` are the cause's.

```json
{"id": "t2#7", "kind": "event", "action": "ITEM_UPDATED", "task": "t2", "item": "runner-git",
 "author": "claude-implementer", "cause": "t2.10",
 "changes": {"state": "asked", "ask": "t2.10"}, "timestamp": 1794839677.8}
```

`changes` holds only the fields that changed. A field set to `null` is cleared.

Patches are not part of a task's record stream: `_load_blackboard` puts them in the task's
`patches`, not in `entries` / `events`, and the dashboard's replay leaves them out of the `events`
it sends. So `bb show --all`, the thread, the timeline and every reader of `entries` are unchanged.
They do take event numbers: the events after an item write are numbered past its patches.

### Item fields

| Field | Values | Set by |
|---|---|---|
| `state` | `open` · `running` · `asked` · `approval` · `blocked` · `done` · `dropped` | every transition below |
| `attempts` | int: runs that count toward `max_attempts` since the last RETRY | start of a counting run (+1); its finish with a billing failure (-1); RETRY (0) |
| `turns` | int: every run of the item, reply and comment turns included | run start (+1) |
| `cost_usd` | float: what the item's runs cost so far | run finish (+ the run's cost) |
| `session` | the session the next resume uses | run start (the run's, null without one) / finish; a `fresh` reply clears it |
| `run` | AGENT_STARTED id of the open run (comment turns aside), or null | run start; run finish (null) |
| `ask` | the open ASK's id, or null | ASK; the acting reply, APPROVE or RETRY that answers it (null) |
| `reply` | the reply the next run must read (`open_reply` today), or null | an acting reply; the next REPORT or BLOCKED of the item (null), unless the reply is queued on the run that wrote it |
| `queued` | true when `reply` was written while `run` was open | the reply; the finish of the run it was queued on (false) |
| `result` | the REPORT that stands, or null | REPORT (not the one of a run a reply is queued on); a follow-up reply (null) |
| `block` | the BLOCKED that blocks the item, or null | BLOCKED (as `result`); RETRY or an acting reply (null); on a `human` item also a comment |
| `resolved` | `{by, how, via}`: who closed the question, `answered` (a reply) / `resolved` (Resolve, Reply & resolve) / `approved`, and the record | the acting reply or APPROVE that answers an ASK or approves; RESOLVE; a new ASK (null) |
| `approved` | APPROVE id, or null | APPROVE |
| `comment` | the last comment (a person's `open` reply) of the present wait, or null | a comment; ASK, or the REPORT of an agent's item (null: a new wait) |
| `comment_seen` | the last comment a comment turn has answered | comment turn start: `comment`; ASK, REPORT, a comment RETRY, any RETRY of a `human` item (null) |
| `comment_run` | AGENT_STARTED id of the open comment turn, or null | comment turn start; its finish (null) |
| `comment_failed` | the failed comment turn's AGENT_FINISHED id, or null | a comment turn that fails; one that ends ok, a comment RETRY (null) |

`state` is one function of the other fields (`items.stored_state`), first match wins as in today's
`item_state`: `done` (`result`, and approved if the item needs it; a `human` item: `result` or
`resolved`), `dropped`, `blocked` (`block`), `running` (`run`), `approval` (reported, not approved),
`asked` (`ask`), `approval` (not approved, not run yet), `open`. So `done` and `blocked` hold while the
run that wrote them is still open, as today, and an ASK shows as `asked` once its run ends.

`attempts` counts at the start, not the finish: today's count includes the open run, and a RETRY
written while a run is still open must leave it at 0. A reply turn (`work.reply`, `work.answer` on
old boards) and a comment turn never count.

A comment turn is due when the item waits for a person (`items.waits_how`: asked, reported and not
approved, or an open `human` item) and `comment` differs from `comment_seen`: the cursor of
question-thread-plan.md, stored instead of found. A failed turn leaves `comment_seen` at its
comment, so it is not run again until a comment RETRY clears it; `comment_failed` is for the page.

What stays **derived** at read time, because it depends on other items or on the task and not
on this item's history: `ready` vs `waiting` (an `open` item whose `after` items are all `done`,
whose task is not held, and, for an `approve` item, that is approved), "waits for you"
(`asked`, `approval`, or an open `human` item whose dependencies are done), and the task's
`idle` / `why_idle`. These are one-line checks over stored fields, with no ordering rules.

The dashboard's `state` / `waits_for` keep their current values: `asked` and `approval` read as
`waiting` with `waits_for` `answer` / `approval`, and `open` reads as `ready` or `waiting`. The
API's item shape does not change; `attempts`, `turns` and `cost_usd` are added to it.

### Transitions

One table, owned by `core/items.py` (`next_state(item, event) -> changes`), used by every
write path. A write that the table refuses raises `ItemRejected`, as the guards do today.

| Event | From | Changes |
|---|---|---|
| ITEM (add) | – | `state: open` (`approval` for an `approve` item), counters 0 |
| run start (item turn) | `open`, `asked`, `approval` | `state: running`, `run`, `session`, `turns+1`, `attempts+1` |
| run start (reply turn) | the same | as above without `attempts+1` |
| run start (comment turn) | the same | `comment_run`, `comment_seen`, `turns+1`; state unchanged |
| run finish | any | `run: null`, `queued: false`, `cost_usd+`, `session`; `attempts-1` after a billing failure; `state` leaves `running`: `asked` after an ASK, else `open` (the restart gate decides). A REPORT or BLOCKED of the run has moved it already |
| comment turn finish | any | `comment_run: null`, `cost_usd+`, `comment_failed` (the finish when it failed, else null) |
| REPORT | any but `done`, `dropped` | `result`, `reply: null`, `comment` / `comment_seen: null`; `state: done`, or `approval` (once its run ends) for an unapproved `approve` item |
| REPORT, BLOCKED of the run a reply is queued on | `running` | nothing |
| ASK | any but `done`, `dropped`, `blocked`; not a `human` item; not asked | `ask`, `resolved: null`, `comment` / `comment_seen: null`; `state: asked` (in a run: at its finish) |
| BLOCKED (gate, harness, reject) | any but `done`, `dropped`, `blocked` | `state: blocked`, `block`, `reply: null` |
| reply (acting) | `asked` | `state: open`, `ask: null`, `reply`, `resolved` (`answered`) |
| reply | `blocked` | `state: open`, `block: null`, `reply` |
| reply | `running` | `reply`, `queued: true` (`ask: null`, `resolved` when the run asked) |
| reply | `done` | `state: open`, `result: null`, `reply` (follow-up) |
| reply | `open`, `approval` | `reply` (more brief; approves nothing) |
| reply, `fresh` | as above | also `session: null` |
| reply without `open` (old boards) | `human` item | `state: done`, `reply`, `resolved` (`answered`) |
| reply (`open`, a comment) | any but `dropped`, a done `human` item | `comment`; on a blocked `human` item also `state: open`, `block: null` |
| reply (`reject`) | a `human`, asked or unapproved item | nothing: the BLOCKED written with it moves the item |
| Resolve / Reply & resolve | `asked` | as an acting reply, with `resolved` (`resolved`) |
| Resolve / APPROVE | `approval` | `state: done` (reported) or `open` (approved to start), `approved`, `ask: null`, `resolved` (`approved`) |
| Resolve (RESOLVE) | `human` item | `state: done`, `resolved` |
| RETRY | `blocked` | `state: open`, `block: null`, `ask: null`, `attempts: 0`; `reply` stays; a `human` item: `comment_seen: null` |
| RETRY (`comment`) | waits for a person, no comment turn running | `comment_seen: null`, `comment_failed: null` |
| DROP | any but `done`, `dropped` | `state: dropped`; nothing moves it afterwards |
| run dropped / dead (scheduler) | `running` | as run finish with outcome `dropped` |

The From column is what `next_state` refuses (ItemRejected) and what the write paths' guards
refuse today. `start_run` and `finish_run` check nothing today, so a run event is applied from any
state (`guard=False`).

Every row is a decision someone already makes in today's code. The difference is that it is
written down once, at that point, instead of being re-derived from the record order.

## Writing

All item writes go through `Blackboard._write_items` under LOCK_EX (ask, block, reply, resolve,
approve, retry, drop, report, add) or through `claim_run` / `start_run` / `finish_run`. The patch is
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

In phase 1 the write paths' own guards (today's derivation) still refuse what they refuse, and
`_set_item` applies the table without its guard, so a disagreement between the two cannot refuse a
write. Phase 3 turns the table's guard on and deletes theirs.

A record that moves nothing gets no patch (a rejecting reply, the REPORT of a run a reply is queued
on). An item with no stored `state` (a board from before patches) gets none either, until it is
migrated.

Write paths covered:

- `core/blackboard.py`: `add_items`, `drop_items`, `retry_item`, `approve_item`, `resolve_item`,
  `retry_comment_turn`, `reply_task`, `block_item`, `ask_item`, `report_item` (its REPORT, DROP,
  RETRYs and ITEMs each get theirs), `claim_run`, `start_run`, `finish_run`.
- Their callers need no change: `agents/runner.py`, `agents/runs.py`, `harness/scheduler.py`
  (restarts exhausted → `block_item`; dead run → `finish_run(DROPPED)`), the CLI and the server's
  item actions. `dashboard._append_action` writes task records only (TASK_UPDATED, TASK_SETTINGS,
  RESOLVE_TASK), never an item's, so it stays as it is.

## Reading

`items.fold(entries) -> {key: ItemFields}`: ITEM fields, then each `ITEM_UPDATED.changes` merged
in board order (`null` clears, unknown fields are kept; an item without a patch has no `state`).
`ItemFields` is a plain dict: `ItemState` is today's name for the derived state. For a loaded task
it is `fold(task["entries"] + task["patches"])`. For reading, this replaces `_Board`, `is_asked`,
`open_reply`'s window logic, `_settled`, `_queued`, `attempts_for_item`, `run_cost` per item and the
JS equivalents; those functions stay in the tree only as the migration oracle (see *Phases* 3 and
the phase-3 deviations in *Consistency*), renamed `_derived_*` where they clash with the readers.

- `get_blackboard_state` and `dashboard.cached_fold` attach the folded items to each task.
- The gates read `item.attempts`, `item.reply`, `item.state` instead of scanning entries.
- `open_reply` keeps building the run's prompt (the reply text, earlier replies, the thread's
  comments), but starts from `item.reply` instead of finding it.
- The dashboard API returns the folded fields; `thread.js` / `models.js` stop computing
  attempts, cost and state, and only group records into the thread for display.

## Consistency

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
- **Derived vs stored disagree.** During phase 1 both exist; the shadow test (`tests/shadow.py`,
  run by `tests/conftest.py` after every test on every board it left behind, and by
  `tests/test_item_shadow.py`) asserts they agree after every record. Disagreements are bugs in one
  of the two.
- **Known disagreement: a reply queued on a run that then ends with REPORT or BLOCKED.** Today's
  `_queued` holds for the item's state until the *next* run starts, and for `open_reply` until the
  queued-on run finishes. So today (1) once the reply's own turn starts, the first run's REPORT
  counts after all: the item reads `done` while that turn runs, and the turn's own REPORT is refused
  ("already done"); a BLOCKED likewise blocks it from then on; (2) a REPORT or BLOCKED written
  outside a run after the first run ended is ignored until the next run starts. The stored state
  follows this design instead: `queued` ends with the run, that run's REPORT / BLOCKED never
  counts, a later one counts at once. Phase 1 changes no behaviour, so today's reading stands until
  phase 3; the shadow test leaves this case out (`shadow.queued_outcome`) and
  `test_item_shadow.py` pins both readings. **Phase 3 lands this change:** the live readers now
  read the stored fold, so a reply queued on a run that reports or blocks no longer reads `done`
  mid-turn, and a REPORT after the run ended counts at once. `test_item_shadow.py`'s pins now assert
  the live reader gives the stored reading (`_live`) and the old derivation (`_derived`) the former
  one; the shadow's `queued_outcome` skip stays, since stored and derived still differ there.

### Phase-3 deviations from this design

- **The old derivation is kept, not deleted.** This design's phase-3 bullet said to delete
  `_Board`'s rules, `is_asked`, `_settled`, `_queued` and `attempts_for_item`. They are kept
  instead, because `tests/shadow.py` (the autouse shadow check, still run through phase 3) and
  `tests/test_migration.py` use the old record-order derivation as the **independent oracle** that
  proves `replay` / `migrate-items` store the state the old code read. Deleting it would leave the
  migration cross-check comparing the stored reading against itself. The old functions are renamed
  `_derived_board` / `_derived_state` / `_derived_root_kind` / `_derived_awaits_approval` /
  `_derived_comment_due` / `_derived_open_reply` where their names clash with the new stored
  readers; `is_asked`, `pending`, `_queued`, `_settled` and `attempts_for_item` keep their names
  (nothing in `blast/` calls them). No production code path reads the derivation.
- **The retry gate reads `pending_reply`, not raw `reply`.** The phase-3 bullet said the gate reads
  `item.reply`. A reply that already had its (failed) turn still has `reply` set until the next
  REPORT / BLOCKED, so reading `reply` alone would hand it a second free turn. The gate reads
  `pending_reply` (the stored `reply` with no run of the item after it), which preserves today's
  behaviour; `test_admit.py`'s retry-gate test pins it.
- **A torn ASK patch now reads as the pre-ASK state.** Before phase 3 a reader re-derived state from
  the records and so saw a torn-off ASK. Since phase 3 the reader reads the stored fold, where the
  torn patch was never applied, so the item reads as it did before the ASK until `bb doctor` repairs
  it. `test_blackboard.py`'s torn-batch test is updated to expect this (it asserted `waiting`; it now
  asserts `ready`). This is the intended consequence of "the dashboard renders state; it does not
  infer it".
- **Refusal messages speak the stored state, not the derived one.** The write paths' own guards
  reported the six-value derived state ("ready" / "waiting"); the table's guard has only the item's
  stored fields, so it reports the finer stored state ("open"). `test_cli.py`'s retry refusal is
  updated from "is ready, not blocked" to "is open, not blocked"; `test_blackboard.py`'s refusal
  tests match on the "not blocked" substring and are unaffected.

## Migration

Existing boards have no patches. Migration is per item, not per task: since phase 1 a new item on
an old task gets patches while the task's older items have none, and the write paths leave an item
without a stored `state` alone. `blast bb migrate-items` (run once per project, also run by the
server on start when a task has an item whose fold has no `state`):

1. Replays the task with today's derivation (kept for this, then deleted).
2. Appends one `ITEM_UPDATED` per unmigrated item with its whole current state (`author: "blast"`,
   `cause: null`). `tests/shadow.py` `replay` gives that state by applying the table to every
   record; the old derivation checks it (they differ only in the known case under *Consistency*).

Older history keeps no per-step patches; the thread does not need them, since it shows
messages. A reader does not have to write to read: `items.folded` reads a task's items with their
stored state and, for an item with no patch, falls back to `items.replay` (the table applied to
every record) so it reads as `migrate-items` would write it. The actual write-migration happens
through `blast bb migrate-items` (run once per project) and the server's auto-migration on start,
which runs `migrate_items` for any project whose board has an item whose fold has no `state`
(the per-task `items.unmigrated` check short-circuits before any write, so a migrated board is
left alone).

## Tests

Today's suites test the inference as much as the behaviour: many tests build a record sequence
and assert what state it adds up to. With state written by transitions, those become rows of
one table-driven test (`test_item_transitions.py`: from-state, event, expected `changes`, or
`ItemRejected`), plus one test for `fold`. End-to-end tests stay as the safety net: they drive
the real write paths and must pass unchanged across the phases.

Sorted from the test names and a read of the rules they cover; each file is checked again when
its phase lands. Eleven `test_dashboard_js.py` and three `test_dashboard_dom.py` tests already
fail today (before and after phase 1): their assertions no longer match the code.

### Remove: the rule moves into the transition table (phase 3)

`tests/test_items.py` (23 of 75):
- `test_state_done_by_report`, `test_state_done_by_accepting_human_reply_only_for_human_items`,
  `test_state_dropped`, `test_state_blocked_until_retry`, `test_state_running_from_the_running_set`,
  `test_state_first_match_wins`
- `test_reply_on_a_never_ran_item_is_pending_until_a_run_starts`, `test_reply_clears_a_block`,
  `test_reply_answers_an_ask`, `test_reply_on_a_done_item_reopens_it_until_a_new_report`,
  `test_reply_queued_during_a_run_keeps_its_report_from_closing_the_item`,
  `test_reply_queued_during_a_run_keeps_its_block_from_holding_the_item`,
  `test_report_outside_a_run_settles_a_pending_reply`, `test_reply_then_retry`, `test_reply_then_drop`,
  `test_open_reply_outlives_a_failed_run_until_a_report_or_block_settles_it`,
  `test_a_settled_reply_is_not_handed_to_a_later_run`, `test_rejecting_reply_is_not_a_reply`
- `test_comment_turns_change_no_state_of_the_question`,
  `test_an_open_reply_discusses_an_asked_item_and_a_resolve_answers_it`,
  `test_an_approve_item_that_reported_awaits_approval_and_may_ask`,
  `test_a_failed_comment_turn_is_not_run_again_until_a_retry`
- `test_run_cost_sums_only_numeric_costs_of_finished_runs` (per-item cost is a `cost_usd` row;
  the task total keeps its own test)

`tests/test_admit.py` (2 of 12): `test_retry_count_restarts_after_retry_record`,
`test_billing_errors_do_not_count`.

`tests/test_runs.py` (1 of 58): `test_attempts_for_item_counts_since_retry_and_skips_billing`.

`tests/test_dashboard.py` (4 of 60): `test_a_reported_item_that_also_asked_waits_for_approval`,
`test_replay_lists_items_by_state_and_what_waits_for_a_person`,
`test_items_view_shows_an_agents_question_as_waiting_for_an_answer`,
`test_items_view_keeps_a_question_open_while_a_comment_turn_runs`. One new test replaces them:
`items_view` passes the folded fields through and maps `asked` / `approval` / `open` to today's
`state` and `waits_for`.

`tests/test_blackboard.py` (1 of 73): `test_a_reply_written_before_replies_stayed_open_still_settles_a_human_item`
(a legacy-board rule; phase 2 added a migration fixture of it in `test_migration.py` and left the
original in place, to be removed in phase 3).

### Remove with the JS inference (phase 4)

`tests/integration/test_dashboard_js.py` (8 of 32), the ones that rebuild state, attempts or
resolution from records:
- `test_retried_item_with_second_run_moves_to_latest_attempt_and_folds_prior_attempt`
- `test_comment_turns_are_no_attempts_and_asks_fold_into_their_item`
- `test_main_timeline_drops_a_block_a_reply_cleared_and_links_each_item_thread` (failing today)
- `test_a_thread_root_is_resolved_by_approve_resolve_reply_or_resolve_and_says_so` (failing today)
- `test_a_retry_makes_the_failed_comment_turn_due_again`
- `test_a_thread_root_reads_result_ask_comments_and_the_proposal` (failing today)
- `test_a_question_under_a_message_is_the_agents_message_with_a_thread_and_its_answer_once_resolved` (failing today)
- `test_a_root_with_one_person_comment_has_a_one_reply_link` (failing today)

`tests/integration/test_dashboard_dom.py`: `test_a_thread_root_draws_its_ask_as_a_comment_and_the_resolved_line`
(failing today) is rewritten on fixtures that carry folded items, as are the other two failing
DOM tests if they still fail then.

### Keep, rewritten onto stored fields

- `test_items.py`: the comment-turn due tests (`test_a_reply_on_a_question_makes_one_comment_turn_due`,
  `test_replies_written_during_a_turn_are_the_next_turns_batch`,
  `test_no_comment_turn_on_a_done_dropped_blocked_or_unasked_question`,
  `test_a_question_no_item_asked_is_answered_by_the_default_role`,
  `test_a_failed_comment_turn_on_a_root_waits_for_a_comment_retry_that_touches_nothing_else`) read
  `comment_seen` / `comment_failed`; `test_open_reply_lists_the_earlier_unsettled_replies_since_the_last_run`
  and `test_thread_comments_lists_people_and_the_agents_good_comments` keep testing the run's
  prompt, starting from `item.reply`; `test_reply_on_a_done_item_waits_for_its_dependencies`.
- `test_admit.py`: the retry-gate tests that remain read `item.attempts` and `item.reply`.
- `test_dashboard_js.py`: `test_status_line_of_a_question_by_state`,
  `test_dashboard_item_action_models_by_state`, `test_item_composer_offers_the_buttons_the_state_allows`
  take `state` / `ask` / `resolved` from the item instead of deriving them.

### Keep as they are

- **Derived at read time:** in `test_items.py`, ready / waiting on dependencies, held, over budget,
  `idle`, `why_idle`, `dependants`, `waits_on_person`, and every `test_add_*` validation test.
- **Write paths:** `test_blackboard.py`'s reply / resolve / retry / approve / drop / report tests:
  they check refusals and the records written. Each gains an assertion on the patch it writes.
- **End to end, the safety net:** all of `test_scheduler.py` (63), `test_runs.py` (57),
  `test_comment_turn.py` (11), and `test_cli.py`'s report / block / show tests. They drive the
  real write paths and must pass unchanged in every phase.
- `test_runs.py::test_old_board_answer_runs_are_not_attempts_and_a_follow_up_resumes` moves to
  the migration tests as a fixture of an old board (phase 2 added `test_migration.py`'s
  `test_old_board_answer_runs_are_not_attempts_migrates` and left the original in place).

### Add

Done in phase 1:

- `test_item_transitions.py`: the transition table, one row per case above, plus illegal moves;
  `fold` (merge order, `null` clears, unknown fields kept); `unpatched`.
- Shadow test (phases 1 to 2), `tests/shadow.py`: an autouse fixture replays every board a test
  leaves under its `tmp_path` (and the in-memory boards of `test_items.py`) after every record, with
  the table and with the old derivation; on boards the write paths wrote, the patches on the board
  must be the ones the table gives, none may be missing, and the table's guard may refuse no
  record that is there. `test_item_shadow.py` adds random walks through the write paths and the
  boards under `test_blast_home/` (they predate work items: no items, nothing to compare).
- Torn batch (`test_blackboard.py`): a message whose patch was torn off is logged by replay.
- `test_blackboard.py`'s write-path tests assert the patch each writes.

Still to add:

- Migration (`test_migration.py`, done in phase 2): an old board gets one patch per item matching
  the old derivation; a migrated board is left alone; `dry_run` writes nothing; per item, not per
  task (a task with new and old items patches only the old ones). The two legacy-board fixtures
  (`test_a_reply_written_before_replies_stayed_open_still_settles_a_human_item`,
  `test_old_board_answer_runs_are_not_attempts_and_a_follow_up_resumes`) are added here as
  migration fixtures; the originals stay in place.

## Phases

1. **Record and fold (done).** `ITEM_UPDATED` in `core/common.py` (event, required fields),
   `next_state`, `fold` and `unpatched` in `core/items.py`, `_set_item` in every write path, the
   shadow test against the old derivation, `test_item_transitions.py`. Nothing reads the new
   fields yet.
2. **Migrate (done).** `bb migrate-items`, run on the user's boards, and the server's
   auto-migration on start; the shadow test runs on them. `items.folded` reads an unmigrated item
   transparently via `replay`, so no reader has to write to read.
3. **Python readers (done).** Scheduler, gates, `bb` and `dashboard.items_view` read the fold;
   the transition table's guard is on (message writes refuse an illegal move via `ItemRejected`;
   run events stay `guard=False`), and the write paths' own derivation-based guards are gone.
   `_Board`'s rules, `is_asked`, `_settled`, `_queued`, `open_reply`'s window logic and
   `attempts_for_item` are **not deleted**: they are kept, renamed `_derived_*` where they clash
   with the new stored readers, as the migration oracle (see *Consistency* and the deviations
   below). The Python tests under *Tests: Remove* are deleted.
4. **Dashboard (done).** The API returns `attempts`, `turns`, `cost_usd`, `ask`, `resolved`;
   `models.js` and `thread.js` read those fields (item cost from the stored fold, `state` / `ask` /
   `resolved` from the API) instead of inferring state, attempts and cost, and only group records
   into the thread for display. The eight inference-only `test_dashboard_js.py` tests listed below
   are deleted; the js keepers and the thread-root DOM test read the stored fields. The three
   `test_dashboard_dom.py` tests the design flagged as stale (`components.mjs`, `page.mjs`) were
   rewritten onto the current component APIs and the regenerated golden (see *Status*), so the whole
   integration suite is green.

Each phase ships and is usable alone; phase 1 changes no behaviour.

## Open questions

- **`state` names.** Settled in phase 1: the finer states are stored and today's `waiting` /
  `ready` are derived (the shadow test does exactly that).
- **Task-level state.** `held`, status and budget use TASK_UPDATED / TASK_SETTINGS already, so
  they are fine. Should `planned` vs `running` at the task level move into the same pattern later?
- **Patch per message, or per run.** Settled in phase 1: per message. A REPORT or BLOCKED moves
  `state` at once, also inside a run (dependants may start before the run ends, as today); an ASK
  writes `ask` and the finish writes `state: asked`.
- **Replay cost.** `_load_blackboard` runs `unpatched` over every task that has patches, on every
  load: one more linear pass. Fine for boards of thousands of records; move it to `bb doctor` if
  it shows.
- **`bb doctor`.** Needed only if torn writes happen in practice; maybe a log line is enough.
