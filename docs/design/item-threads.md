# Item threads: reply to any item, a thread view, a session later

Status: phases 1, 2 and 3 are built; phase 4 is not started. Follows [work-items.md](work-items.md) (*People*). The design mocks (v1 to v4) were removed once the page was built; the dashboard under `blast/static` is the reference. Item state now lives on the board as `ITEM_UPDATED` events ([item-state.md](item-state.md)), so the "derived state" rules below describe what that state means, not how it is computed. Later changes: the main timeline shows one plain line per item (so the "main timeline: unchanged" and inline quick reply notes below are stale), and the thread view also has a "Reply & resolve" button. The "Message the planner" box is drawn but disabled (no endpoint).

## Problem

1. A blocked item takes one answer, a RETRY note: no back and forth with the agent.
2. That answer becomes "attempt 2", so the history reads as failures, not as a conversation.
3. A done item is closed for good: no follow-up, no extra requirement, no pointer to another report.

## Goal

- **An item is a thread**: its brief, each agent turn, each person's reply, in board order.
- **Reply is the one verb**: a person replies to an item in any open state; the state decides what
  the reply does. Answer, retry and follow-up are all replies.
- **A thread view**: open an item to see only its thread, with the main timeline beside it.
- **Later, a live session**: resume the item's Claude session interactively.

## Terms

| Term | Meaning |
|---|---|
| thread | the item's records: ITEM, AGENT_STARTED / AGENT_FINISHED, REPORT, BLOCKED, ASK, HUMAN_REPLY, APPROVE, RETRY, DROP (all carry the item key) |
| turn | one run of the item; replaces "attempt" in the UI |
| reply | a person's accepting HUMAN_REPLY on the item |
| pending reply | a reply with no AGENT_STARTED of the item after it |

## Reply semantics

| Item state | A reply | Next turn |
|---|---|---|
| waiting / ready (never ran) | adds to the brief | the first run reads it |
| asked, or reported and awaiting approval | discusses: an `open` reply, one headless comment turn from the item's session, no state change of its own, except that on an asked item a `<resolution>` in the agent's comment makes the harness write the Resolve. Resolve answers (asked: the note is the answer) or approves | a comment turn per reply; on Resolve of an asked item, `claude --resume` of the session with the note as the answer |
| blocked | clears the block | resumes the session |
| running | queued | starts when the run ends; that run's REPORT does not close the item |
| done | follow-up: the item reopens | resumes the session; the new REPORT supersedes the old one |
| `human` item (legacy; nothing new creates it: a question is `--ask` on the item that needs the answer) | a turn of the conversation with the director item that proposed it (`by`); the item stays open | `claude --resume` of that item's session; `blast bb settle` / Resolve closes it |
| dropped, director item (any role that directs), closed task | refused | - |

- A comment turn writes nothing itself; the Resolve is written by a person, or by the runner after an ok comment turn on an asked item that ends with `<resolution>` (never for approval or `human` items; no tag leaves the thread open). See `question-thread-plan.md`.
- `fresh: true` starts a new session instead of resuming. This is "Start fresh" in the UI.
- Reply turns spend the task budget and do not count toward `max_attempts`.
- A follow-up does not re-run dependants that are already done.

## What is left out, on purpose

| Not now | Instead | Later, if needed |
|---|---|---|
| `interrupt` on a running item | replies queue | stop the run, then start the reply turn |
| replies on a closed task | refused; the dashboard hides the composer | a REOPENED record |
| replies on the planner's item | refused. A task-level message does not exist yet: no endpoint, and the planner's prompt does not read one | a task-level message, or reopen the planner on its session |
| structured `refs` and quote records | tokens in the reply text: `@item`, `[[ref]]`, and a quote as a `>` block with its source | structured refs |
| a new record for "Start fresh" | a `fresh` field on HUMAN_REPLY | - |
| session fallback logic after a failed run | automatic restarts as today; once they run out, the item waits in its thread (*Failed runs*) | - |
| the whole thread in a fresh session's prompt | Start fresh gets today's worker prompt plus the reply, as a RETRY note does now | - |
| SESSION_OPENED / SESSION_CLOSED, a web terminal | "Open session" copies `cd <cwd> && claude --resume <sid>`, offered only when the item is not running or ready | the lease (phase 4) |
| server-side thread assembly with timestamp windows | the thread is the records that carry the item key, in board order | - |

## Board records

| Record | Change |
|---|---|
| HUMAN_REPLY | allowed on blocked, done, running, waiting and ready items too. New field `fresh`. `refs` is filled from the text's tokens, after the caller's refs: `@item` is stored as `"@KEY"` when KEY is an item of the task (otherwise ignored), `[[ref]]` as its inner text. |
| AGENT_STARTED | `work.reply` (the HUMAN_REPLY id) on a reply turn; it replaces `work.answer`, which is still read on old boards. |

Nothing else changes. RETRY stays for the CLI and the planner; the dashboard stops writing it.

## Derived state (core/items.py)

All by board position, no timestamps:

- `pending(key)`: the last accepting HUMAN_REPLY on `key` is after the last AGENT_STARTED of `key`.
- `queued(key)`: the last reply was written while a run of `key` was open: the item's last
  AGENT_STARTED is before the reply, and that run's AGENT_FINISHED is not.
- **done**: a REPORT after the last reply, and no queued reply. (`human` items: unchanged.)
- **blocked**: the last BLOCKED is after the last RETRY and after the last reply, and no queued reply.
- **asked**: unchanged (a reply already answers it).
- Otherwise as today: running, ready or waiting (waiting if dependencies, a hold or approval keep it
  back). A reply after the REPORT or BLOCKED of a done or blocked item makes it ready.

Why both conditions: a reply written while a run is going sits before that run's REPORT. Without
"no queued reply", the REPORT would close the item and swallow the queued reply.

Why queued and not pending: the `/blast` session and the CLI write `bb report` and `--blocked` with no
AGENT_STARTED. With "no pending reply", a reply followed by such a REPORT would leave the item open for
good. So a REPORT or BLOCKED written outside a run settles the reply before it; only a reply queued
during a run holds the item open against that run's outcome.

Approval needs no change: an item that already ran has its APPROVE on the board.
`hooks.item_owed` reads this state and needs no change either.

## Reply turns (runner, prompting)

- `item_work` hands the run `reply`, generalising today's `answer` (`pending_answer` is removed;
  `pending_reply` and `open_reply` replace it). It carries the reply, the ASK question if the reply
  answers one, and the earlier unsettled replies written since the item's last run (at most 5). A
  resumed session already holds the rest of the thread.
- A reply turn is a run for a pending reply on an item that has run before. Its AGENT_STARTED carries
  `work.reply`. A reply on an item that never ran is read by a normal first run: no `work.reply`, and
  it counts as an attempt.
- Session: a reply turn resumes the item's latest session, whatever that run's outcome: the thread is
  that session. `fresh` starts a new one. The cap on rounds per session does not apply to reply turns.
- If the session cannot be resumed, the turn fails and lands in the thread like any failed run, where
  Start fresh is the way on. There is no automatic fallback to a fresh session. Two cases: the runner
  finds no session for the item and fails fast without starting an agent (AGENT_FINISHED `error`,
  subtype `resume_failed`); or Claude rejects the resume and the run ends as a normal `error`.
- A reply stays open until a REPORT or BLOCKED settles it. So when a reply turn fails, the automatic
  restart (a fresh session, counted as an attempt) still gets the reply in its prompt.
- Prompt when resuming: the reply text, then a list of what its tokens point at (`@item` → that item's
  latest REPORT summary and handoff path; `[[ref]]` → the ref path to read), plus one line: end with
  `bb report`, `--ask` or `--blocked`. A token that resolves to nothing stays plain text.
- Prompt when fresh: today's worker prompt plus the reply, as a RETRY note is given today.
- `attempts_for_item`: a run with `work.reply` (or the old `work.answer`) is not a new attempt. The
  retry gate lets a pending reply through whatever the attempt count, so a reply on an item whose
  restarts ran out starts a turn instead of a new harness BLOCKED.

## Failed runs

Unchanged behaviour, shown as a thread. A run that ends without REPORT, BLOCKED or ASK (error, timeout,
crash) is a turn in the thread with its outcome and output, not a hidden "attempt".

- Automatic restarts stay as today: up to the item's `max_attempts` (default 3), each a fresh session
  (`last_session` does not resume a failed one). Each restart is its own turn in the thread.
- When they run out, the scheduler writes the harness BLOCKED with the last run's output, as today, and the
  item waits on a person in its thread. A reply resumes the item's latest session; Start fresh opens a new one.
- The agent still decides for itself when to stop: `bb report --blocked` or `--ask` ends the item at once,
  without waiting for restarts.
- Billing failures still burn no attempt and wait for the backoff.

## Dashboard

**Phase 2, v4: the thread view.** Opening an item (from its "N messages" link, or the "Needs you" banner)
switches the center to that item; Esc goes back.

- Center: the item header (state, turns, cost, session), the brief, then the thread: turns
  (older ones folded to one line), replies with their quotes, a divider per resumed session.
  The composer is docked at the bottom: quote chip, `@` / `#` / `[[` completion, and the buttons the
  state allows: Reply, Start fresh, Open session (copies the command), Drop.
- Right: a Timeline tab (the main timeline compact, click to switch) next to Files, plus artifacts.
  Select text in a ref, then "Quote in reply". The tab, top to bottom:
  - A summary strip `.rt-summary`: `6/6 done · $5.62 · 14m` (done/total, spend and run time only when
    > 0; no diff stats; absent without work items).
  - One row per item: marker, title, role, time; the result preview (or, for an item not yet done, its
    acceptance line); then only what exists: **form chips** (`verdict: pass`, short single-line values
    reusing `formTone`), **long-field pills** (`findings ▸`/`▾`: click expands the Markdown inside the row,
    state persisted under `rt-form:<task>:<item>:<field>`), a muted `owes: verdict` for an unfinished agent
    item's unfilled fields, and a facts line `.rt-facts` (duration, cost, short model, `N turns` when > 1,
    `N replies` when > 0, `after p2` while waiting). An item with none of these shows no empty chip or line.
    The open item is the highlighted row with a left accent bar; there is no separate "open" line.
    Rows carry no diff pill: diffs live in the centre panel and the Changes tab.
  - Artifacts, never `*.diff`, each naming its source item (`p1`, `review-2/suite`) at the right; the
    full path, turn and item title are the tooltip. `.log` and handoff `.md` files carry a small kind tag.
    On the main timeline there is one "Artifacts" section; with an item open it splits into "This item"
    (always open) and a collapsible "Other task artifacts" (collapsed while This item has files, open
    otherwise; the toggle persists under `rt-other:<task>:<item>`).
  The page has no Refs tab: changes open from a turn's "Changes" link and the Changes tab.
- Main timeline (no item open): unchanged, plus a "Needs you" banner, a "N messages" link on each
  item, and a reply (not a RETRY) from a blocked item's box. A BLOCKED cleared by a reply is no longer
  shown as current. The "Message the planner" box is drawn but disabled: it needs the task-level
  message above. Remove it or build the backend for it.
- `#` completes the task's board record ids (for example `t1.15`).
- Approve and Reject stay in the composer for `human` items and items waiting for approval.
- Completion needs no endpoint: the task's items and refs are already in the page's data.
- Built as the first Preact view; it replaces `storyItems` / `renderStoryBlock` / `renderPriorBlock`
  only inside the thread view; the main timeline keeps its renderer until later.

**Phase 3, v3: inline quick reply.** On the main timeline, "↩ Reply" opens a one-line composer under
the item, and its last messages show indented. It reuses the phase 2 composer and data.

## Plan

**Phase 1: backend (two commits, no UI change).**

1. `core/items.py`: `pending` / `pending_reply`, `queued`, the done and blocked rules above.
   Tests in `test_items.py`: reply on blocked, asked, done, running (queued), never-ran;
   reply then RETRY; reply then DROP; a REPORT after a queued reply keeps the item open;
   a REPORT or BLOCKED outside a run settles the reply.
2. `core/blackboard.py` `reply_task`: accept the new states, refuse dropped and director items, take `fresh`,
   fill `refs` from tokens. CLI `blast bb reply <task>/<item> --summary TEXT [--fresh]` (the existing
   flag is kept); `/api/items/reply` passes `fresh`. Tests in `test_blackboard.py`, `test_cli.py`,
   `test_dashboard.py` (where the `/api/items/*` tests live).
3. `harness/runs.py` attempts; `agents/prompting.py` (`item_work`, `reply_lines`, token expansion); `agents/runner.py`:
   a reply resumes the item's latest session whatever its outcome, and writes `work.reply`. Old boards with
   `work.answer` keep working. Tests in `test_runs.py`, `test_handlers.py`, and an end-to-end case with
   a scripted agent run by the scheduler (`fake_agent.py` cannot write to the board): block → reply → resumed turn → REPORT → follow-up → new REPORT, and
   failed runs until restarts run out → harness BLOCKED → reply → resumed turn.
4. `blast/prompts/step_task.md`: a person may reply after a REPORT; answer in the same session.
   The `/blast` skill: document `bb reply` on any item.

**Phase 2: v4 thread view (Preact).** Route `#<task>/<item>`, item header, thread, docked composer,
right Timeline tab, quote from refs, "N messages" link on the main timeline. Done, except
"Message the planner" (disabled, see *Dashboard*). A queued reply on a running item and Open session's copy
were first checked in a browser in phase 3 (see below).
`test_dashboard_js.py` for the thread grouping and the composer's buttons per state.

**Phase 3: v3 inline quick reply** on the main timeline. Done. "↩ Reply" sits on the "N messages" line of each
item block (`story.js` `InlineReply`; the model is `inlineReplyLink` / `inlineReplyModel` in `lib/thread.js`). It
opens the phase 2 composer in `compact` form (Reply only; Enter sends, Esc closes, `@` / `#` / `[[` completion
works) on the same draft as the thread view, under the item's last three turns and replies from `itemThread`,
indented. Sending goes through `itemComposerAction`, the same path as the thread view; the box then closes and the
messages stay until "Hide". One box is open at a time. Differences from the spec: the link is left out where the
block already has a reply box (blocked, asked), so there are not two; and the messages stay shown after the box
closes. Checked in a browser (headless Chrome against a scratch board, no agents): open, Esc, one at a time,
completion, send; a reply queued on an item with a live run (a fake run on a sleeping pid, not a real agent), which
shows "queued · runs after this turn" inline and in the thread view; and "Open session" copying
`claude --resume <sid>` to the clipboard (clipboard permission granted through the debugging protocol, clicks
dispatched from script, not a hand). The phase 2 note about those two being unchecked no longer holds.
`test_dashboard_js.py` and `tests/integration/js/` cover the gating, the messages and the request.

**Phase 4: interactive session.** SESSION_OPENED / SESSION_CLOSED as a lease (the item counts as running),
stale leases closed on server start, `blast session <task>/<item>`, then a web terminal (pty + SSE +
xterm.js, loopback and token only), and "Summarize to the board" when a session ends without a REPORT.

## Later: the planner plans child threads

A thread is a sequence of turns on one item. The same shape can come from the planner: an item whose
thread is opened by the planner rather than by a failure or a person, for example a fan-out where one item
gets several child threads (one per variant or per shard), each its own turns and replies, and the item's
REPORT merges them. Not in phases 1 to 4. The phase 1 rules are kept open for it: a thread is keyed by its
item, turns resume a session per thread, and nothing assumes one thread per item in the UI's data.

## Open questions

- A task-level message to the planner: a new record and endpoint, and the planner reading it?
- Follow-ups on closed tasks: worth a REOPENED record, or start a new task that cites the old one?
- Replies on the planner's item, to steer a plan in place: phase 3 or never?
