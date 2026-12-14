# Item threads: reply to any item, a thread view, a session later

**[PARTIAL]**（回复与子线程已实现，交互终端和会话租约尚未实现。）

代码依据：[blast/core/items.py](../../blast/core/items.py) · [blast/agents/prompting.py](../../blast/agents/prompting.py) · [blast/static/app/item-view.js](../../blast/static/app/item-view.js)。

Item replies, comment turns, planner messages and nested item views are implemented. Session leases and the interactive terminal remain planned. [Item state](item-state.md) defines persisted transitions. [The dashboard contract](work-item-ui-unification.md) defines current card placement.

> **状态说明（t111）**：continuation 除 `HUMAN_REPLY`、`YIELD` 外还有 `handoff`（review fail 后 resume implementer，`runner.py:384`），见 [form-role-fields.md](form-role-fields.md)。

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

**[DONE]**

| Term | Meaning |
|---|---|
| thread | the item's records: ITEM, AGENT_STARTED / AGENT_FINISHED, REPORT, BLOCKED, HUMAN_REPLY, RETRY, DROP (all carry the item key) |
| turn | one run of the item; replaces "attempt" in the UI |
| reply | a person's accepting HUMAN_REPLY on the item |
| pending reply | a reply with no AGENT_STARTED of the item after it |

## Reply semantics

**[DONE]**

| Item state | A reply | Next turn |
|---|---|---|
| waiting / ready (never ran) | adds to the brief | the first run reads it |
| `human` item (a question: `blast bb ask` on the item that needs the answer) | discusses: an `open` reply, one headless comment turn from the asking item's session, no state change of its own. A person closes it with a report (the form's Submit, or `blast bb report --item`); `blast bb report --item` is the way to close it | a comment turn per reply |
| blocked | clears the block | resumes the session |
| running | queued | starts when the run ends; that run's REPORT does not close the item |
| done | follow-up: the item reopens | resumes the session; the new REPORT supersedes the old one |
| top-level director (`planner` / `chair`) | an instruction creates a numbered item, just like `blast bb msg` or `POST /api/tasks/message`. Explicit comments stay in the target thread | the new item may resume a compatible session of that role |
| dropped, closed or paused task | refused | - |

- A comment turn writes nothing but its comment (the agent's HUMAN_REPLY); a person closes the thread. See `question-thread-plan.md`.
- `fresh: true` starts a new session instead of resuming. This is "Start fresh" in the UI.
- Reply turns spend the task budget and do not count toward `max_attempts`.
- A follow-up does not re-run dependants that are already done.

## What is left out, on purpose

**[PARTIAL]**（已能复制恢复命令，终端接管仍是规划。）

| Not now | Instead | Later, if needed |
|---|---|---|
| `interrupt` on a running item | replies queue | stop the run, then start the reply turn |
| replies on a closed task | refused; the dashboard hides the composer | a REOPENED record |
| structured `refs` and quote records | tokens in the reply text: `@item`, `[[ref]]`, and a quote as a `>` block with its source | structured refs |
| a new record for "Start fresh" | a `fresh` field on HUMAN_REPLY | - |
| session fallback logic after a failed run | automatic restarts as today; once they run out, the item waits in its thread (*Failed runs*) | - |
| the whole thread in a fresh session's prompt | Start fresh gets today's worker prompt plus the reply, as a RETRY note does now | - |
| SESSION_OPENED / SESSION_CLOSED, a web terminal | "Open session" copies `cd <cwd> && claude --resume <sid>`, offered only when the item is not running or ready | the lease (phase 4) |
| server-side thread assembly with timestamp windows | the thread is the records that carry the item key, in board order | - |

## Board records

**[DONE]**

| Record | Change |
|---|---|
| ITEM | a new director instruction stores its text in `input_prompt`, attribution in `author` and message metadata in `why`. Its record id identifies the source of the run. |
| HUMAN_REPLY | worker replies allowed on blocked, done, running, waiting and ready items too. New field `fresh`. `refs` is filled from the text's tokens, after the caller's refs: `@item` is stored as `"@KEY"` when KEY is an item of the task (otherwise ignored), `[[ref]]` as its inner text. |
| AGENT_STARTED | `work.reply` (the HUMAN_REPLY id) on a reply turn. |
| AGENT_STARTED | `work.from` (t153): the ids of the people's records that triggered the run, in board order; absent when none did. |
| HUMAN_REPLY | optional `reply_to` (t153): the id of the record the person replies to (`reply_to` on `POST /api/tasks/message` and `/api/items/reply`). |
| HUMAN_REPLY | `card: true` on a person's message (t153): the dashboard tells it from older records ([conversation-containers](conversation-containers.md)). |

Nothing else changes. RETRY stays for the CLI and the planner; the dashboard stops writing it.

## Derived state (core/items.py)

**[DONE]**

见 [已落盘的状态转换与队列回复](item-state.md#transitions)。

## Reply turns (runner, prompting)

**[DONE]**

- `item_work` hands the run `reply`, (`pending_reply` and `open_reply`). It carries the reply
  and the earlier unsettled replies written since the item's last run (at most 5). A
  resumed session already holds the rest of the thread.
- A reply turn is a run for a pending reply on an item that has run before. Its AGENT_STARTED carries
  `work.reply`. A reply on an item that never ran is read by a normal first run: no `work.reply`, and
  it counts as an attempt.
- `work.from` (`items.start_sources`) says which records a run answers. It never counts for attempts;
  `work.reply` does. It holds the pending reply and every unsettled reply before it, on the first run
  too. On the resume after a YIELD it also holds, per child of that YIELD, the record by which a person
  last answered, rejected or dropped it. Comment turns carry only `work.reply`.
- Session: a reply turn resumes the item's latest session, whatever that run's outcome: the thread is
  that session. `fresh` starts a new one. The cap on rounds per session does not apply to reply turns.
  A reply turn has no age limit.
- A reviewer's new item starts fresh: it never picks up the session of another review item.
- If the session cannot be resumed, the turn fails and lands in the thread like any failed run, where
  Start fresh is the way on. There is no automatic fallback to a fresh session. Two cases: the runner
  finds no session for the item and fails fast without starting an agent (AGENT_FINISHED `error`,
  subtype `resume_failed`); or Claude rejects the resume and the run ends as a normal `error`.
- A reply stays open until a REPORT or BLOCKED settles it. So when a reply turn fails, the automatic
  restart (a fresh session, counted as an attempt) still gets the reply in its prompt.
- Prompt when resuming: the reply text, then a list of what its tokens point at (`@item` → that item's
  latest REPORT summary and handoff path; `[[ref]]` → the ref path to read), plus one line: end with
  `bb report`, `bb ask` or `bb report --blocked REASON`. A token that resolves to nothing stays plain text.
- Prompt when fresh: today's worker prompt plus the reply, as a RETRY note is given today.
- `attempts_for_item`: a run with `work.reply` is not a new attempt. The
  retry gate lets a pending reply through whatever the attempt count, so a reply on an item whose
  restarts ran out starts a turn instead of a new harness BLOCKED.

### Continuation turns (yield return, reply, handoff)

**[DONE]**

An item resumes after its yielded children settle, on a worker reply or on a review handoff. A new director instruction or wake creates a separate item. An earlier director waiting for a human card retains its thread and rejoins the queue when answered. Legacy singleton replies and wakes still resume in place. See [interactive planner](interactive-planner.md).

- **Inputs combine.** A reply written while the item waits on its yielded children (or queued on
  the run that then yields) is not a separate turn: once the children settle, one run starts with
  both `work.yielded` (the children's returns) and `work.reply`, and its AGENT_STARTED records
  both. Neither counts as an attempt. No synthetic reply is written for the yield return: the
  children's own REPORTs are the record.
- **Session.** `fresh` on the reply starts a new session even with a yield return. Otherwise the
  turn resumes the item's latest session. A missing session fails fast (`resume_failed`) only
  when a reply asked for it; a yield return alone starts fresh with the whole brief.
  An automatic continuation (yield return, handoff) also starts fresh when the session finished more
  than the role's `resume_within` ago (3600 s when unset). A fresh prompt carries the item's own
  previous REPORT (`previous_report`).
- **Prompt.** Resumed: the yield return section (`yield_lines`), then the reply section
  (`reply_lines`), in that order, never one dropping the other. Fresh: the full item brief
  followed by both sections.
- **Output.** Every continuation turn adds to the item's one deliverable: its REPORT supersedes
  the earlier one, and its git diff is cumulative over the item's turns
  (step-outputs-and-diff.md, Multi-turn items).

## Failed runs

**[DONE]**

Unchanged behaviour, shown as a thread. A run that ends without REPORT or BLOCKED (error, timeout,
crash) is a turn in the thread with its outcome and output, not a hidden "attempt".

- Automatic restarts stay as today: up to the item's `max_attempts` (default 3), each a fresh session
  (`last_session` does not resume a failed one). Each restart is its own turn in the thread.
- When they run out, the scheduler writes the harness BLOCKED with the last run's output, as today, and the
  item waits on a person in its thread. A reply resumes the item's latest session; Start fresh opens a new one.
- The agent still decides for itself when to stop: `bb report --blocked REASON` or `bb ask` ends the item at once,
  without waiting for restarts.
- Billing failures still burn no attempt and wait for the backoff.

## Dashboard

**[DONE]**

见 [工作项卡片与线程页面，含回复目标和右栏选择](work-item-ui-unification.md)。

## Plan

**[PARTIAL]**（前三阶段已落地，Phase 4 的终端租约与 Web 终端待实现。）

**Phase 1: backend (two commits, no UI change).**

1. `core/items.py`: `pending` / `pending_reply`, `queued`, the done and blocked rules above.
   Tests in `test_items.py`: reply on blocked, asked, done, running (queued), never-ran;
   reply then RETRY; reply then DROP; a REPORT after a queued reply keeps the item open;
   a REPORT or BLOCKED outside a run settles the reply.
2. `core/blackboard.py` `reply_task`: accept the new states, refuse dropped items, take `fresh`,
   fill `refs` from tokens. CLI `blast bb reply <task>/<item> --summary TEXT [--fresh]` (the existing
   flag is kept); `/api/items/reply` passes `fresh`. Tests in `test_blackboard.py`, `test_cli.py`,
   `test_dashboard.py` (where the `/api/items/*` tests live).
3. `harness/runs.py` attempts; `agents/prompting.py` (`item_work`, `reply_lines`, token expansion); `agents/runner.py`:
   a reply resumes the item's latest session whatever its outcome, and writes `work.reply`. Tests in `test_runs.py`, `test_handlers.py`, and an end-to-end case with
   a scripted agent run by the scheduler (`fake_agent.py` cannot write to the board): block → reply → resumed turn → REPORT → follow-up → new REPORT, and
   failed runs until restarts run out → harness BLOCKED → reply → resumed turn.
4. `blast/prompts/step_task.md`: a person may reply after a REPORT; answer in the same session.
   The `/blast` skill: document `bb reply` on any item.

**Phase 2: v4 thread view (Preact).** Route `#<task>/<item>`, item header, thread, docked composer,
right Timeline tab, quote from refs, "N messages" link on the main timeline. Done. A queued reply on a running item and Open session's copy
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

**[TODO] Phase 4: interactive session.** SESSION_OPENED / SESSION_CLOSED as a lease (the item counts as running),
stale leases closed on server start, `blast session <task>/<item>`, then a web terminal (pty + SSE +
xterm.js, loopback and token only), and "Summarize to the board" when a session ends without a REPORT.

## Later: the planner plans child threads

**[DONE]**

Planner-created role-less containers and nested steps are implemented. The container closes on a terminal branch return. See [branch routing](branch-routing-and-waterfall.md#subthread-lifecycle). The proposed independent session lease remains under Phase 4.

## Open questions

**[DONE]**

A reply to a closed task is rejected. A person can reopen the task through its run setting or create a new task citing it.
