# Single-Axis `run` Lifecycle & Unified Subthread Routing

Status: proposed delta on top of `main` (`1eab4da`, after [work-item-forms.md](work-item-forms.md), [work-item-ui-unification.md](work-item-ui-unification.md), [interactive-planner.md](interactive-planner.md), and [context-loader.md](context-loader.md)).

> **状态说明（t111）**：本文的 delta 已实现，下面的 “proposed” 字样仅为历史措辞。t101 之后，review 与返工不再靠 yield：见 §上文 `on_route_stop` 与 in-step pause 处的标注及 [form-role-fields.md](form-role-fields.md)。
Implementation plan: [branch-routing-and-waterfall-plan.md](branch-routing-and-waterfall-plan.md).

> **Scope note — what `main` already has (unchanged here):**
> Persistent single `planner` item (`claude --resume` session continuity), `WAKE` / `HUMAN_REPLY` (`blast bb msg` & `#item-dock` Task Composer), typed worker `form` templates + `staged` / `next` edges, `parent` / `yield` items, unified Main Timeline `StoryBlock` ↔ `ItemView` Subthread (`work-item-ui-unification.md`), and the drained `ChangesCard`.
> **Everything in this document is newly introduced from the `cc-tasks/t8` review.**

---

## 1. Why (Gaps Exposed by `cc-tasks/t8`)

1. **Redundant `auto` boolean splits `run: "running"` into a headless dead-end:**
   `main` stores both `run` (`draft | running | paused | closed`) and `auto` (`false | true`). Starting a task without `auto: true` executes worker forms, but when an `explorer` stops at `next: null` or a `reviewer` reports `verdict: "fail"`, the Planner stays asleep—while CLI (`_started(t)`) and Dashboard (`planNext`) falsely report that the Planner will act next, `draft` shows dual `▶ Start` vs `▶ Auto` buttons, and `blackboard.py` carries a one-shot `start_wake` band-aid.
2. **Global-idle barrier & monolithic cross-branch review stall independent threads:**
   In `t8`, three independent directions shared one pre-planned `review` (`after: [fix-pipeline, fix-linter, deploy-rotator]`), blocking fast work on slow work and forcing all three to re-review when one failed. Worse, `scheduler.py` calls `on_idle` only when the *entire* task is idle, so a slow item or open approval card (`rotate-users-ask-approve`) blocks the Planner from routing a finished `explorer` or failed `reviewer` on an independent thread.
3. **Multi-step threads (`role: None` roots) close prematurely on reactive steps (`next: null`):**
   [work-item-ui-unification.md](work-item-ui-unification.md) already unifies every item as **one Thread Starter + one Subthread (`#<task>/<key>`)**—there is no need for a separate "Waterfall" view or a separate "Subtask" entity. However, in the engine, `ready_containers` (`items.py:1034`) closes a `role: None` thread root as soon as its first child is `done`, *even when that child stopped at `next: null` or `verdict: "fail"`*, preventing the Planner from reactively appending the next steps into that same Subthread.
4. **Planner visibility lacks a signal-vs-plumbing boundary, and CLI `bb show` ignores `parent` threads:**
   Mechanical `WAKE` replans (`added fix → review`) belong folded under `.is-logic`, whereas `WAKE` turns that deliver a standalone human-facing conclusion/hold note without item plumbing are hidden alongside them. Meanwhile, `blast bb show` lists items in flat creation order instead of indenting Subthread items under their `parent`.

---

## 2. Core Model: No Separate "Waterfall" or "Subtask" — Everything Is an Item Thread

1. **One Lifecycle Axis (`run`):** Delete the `auto` boolean. `draft` runs nothing; `running` executes ready worker forms and puts the task's `director` (`"planner"` by default, `"none"` for standalone `bb add --new`) on duty automatically.
2. **One Thread Continuum (Brief, Deliverable, Messages — Gmail-Style Counting):**
   An item's **Deliverable** (`ItemOutput`) is the output of its **latest turn** (`card.primaryTurn` = last run); earlier failed runs fold into `priorAttempts`, earlier settled turns stay in the thread as messages. Counting is Gmail-style: `otherMsg = discussionBlocks.filter(isMessageBlock).length` (people's replies, agent answers, yielded children, earlier settled turns). If `otherMsg === 0` the item is a single pass: `messageCount = 0` and the Deliverable sits right under the Brief with no divider. Otherwise the settled Deliverable is itself a message (`outputInThread`) and `messageCount = otherMsg + 1`. The label reads `1 message` / `N messages` in both the Main Timeline and the `ItemView` divider, so a single-pass item shows no link and a child step inside a Subtask carries no nested badge. Atomic items, replied items and multi-step Subtasks share one continuum:

   | Stage | Shape on Board | Main Timeline (`StoryBlock`) | Inside `#<task>/<key>` (`ItemView`) |
   |---|---|---|---|
   | **A. Atomic Step (`N = 0` messages)** | `role != null`, 1 run $\to$ `REPORT`, `0` children, `0` replies | Single card (`Title` + `↳ Summary` + `Diff`), **no reply link**. | `ItemFullCard` (Brief) + `.th-deliverable` right below it (prior attempts + `ItemOutput` as a `.msg.is-output` row); no `── N messages ──` divider. |
   | **B. Atomic Step Grown by Reply / `yield`** | Person replies on Stage A (or worker `yield`s a child) | Card grows a `.msg-replies` bar (`[You] 2 messages ›`) counting the other messages plus the settled output; preview updates to the latest outcome. | Once any other message exists, the card stays compact (Brief only) and `.th-convo` (`── N messages ──`) orders earlier settled turns, children, replies and the latest-turn `ItemOutput` chronologically by `seq` (queued replies after the output). Turn 1 + Reply + Turn 2 = `3 messages`; yield child + Output + Reply = `3 messages`. While the latest turn runs, its live output is not counted and earlier turns stay unfolded; once it settles they fold. |
   | **C. Genuine Multi-Step Subtask** | `role: null` root (`parent: null`, `next: "done"`) + child steps (`parent: "<root>"`) | 1 Subtask root card (`Title` + latest child takeaway + rolled-up `Diff` + `[E][I][R] 3 messages ›`). | Root `ItemFullCard` (Brief + `ThreadOutcome`, no Deliverable row, no synthetic `.msg.is-output`; count = child steps + comments) + flat chronological stream of self-contained Stage A child step cards + any Subtask-level discussion. |

---

## 3. Rules & Mechanics

### 3.1 Single-Axis `run` Lifecycle (Delete `auto` Boolean)

| Entry / Action | `settings.json` Written | Effect |
|---|---|---|
| `blast bb declare "Title" [--goal ...]` | `{"run": "draft"}` | Nothing runs while in `draft` (zero `draft` vs `auto` contradiction). |
| `blast bb declare ... --running` *(alias `--auto`)* | `{"run": "running"}` | Starts immediately with `director` defaulting to `"planner"`. |
| `blast set <task> --run running` / `▶ Start` | `{"run": "running"}` | Starts task; if 0 items and `director != "none"`, `on_idle(start)` wakes Planner and keeps routing subsequent steps. |
| `blast bb msg <task> "..."` / Task Composer | `{"run": "running"}` on a `draft` | Transitions `draft → running`; on a draft or running task it also promotes `director: "none"` to `"planner"` in the same write. Ensures `ITEM(key="planner")`, and appends `HUMAN_REPLY`. |
| `blast bb add --new "Title" --role R [--running]` | `{"run": "draft" \| "running", "director": "none"}` | Standalone 1-form task (`--auto` accepted as CLI alias for `--running`): item defaults to `next: "done"`, `director` is `"none"`. Runs 1 worker with `0` Planner items and `$0.00` Planner spend (`N = 0` clean). |
| `blast set <task> --director none` | `{"director": "none"}` | Person-directed override: ready worker forms and deterministic `next` chains run under `running`, then park at `Wait` without waking a director. |

Predicates (`blast/core/items.py`):
- `is_runnable_task(t)`: `t.get("run") == "running"`
- `is_directed_task(t)` *(replaces `is_auto_driven(t)`)*: `is_runnable_task(t) and not t.get("flow") and t.get("director") != "none"`

Cleanup: `DIRECTORS` accepts `("planner", "chair", "none")`; `clean_settings` ignores legacy `"auto"` on disk; `_start_wake_role` / `start_wake` (`blackboard.py:1219-1244`) are deleted; `taskDockModel` shows one control per `run` state (`▶ Start`, `⏸ Pause`, `▶ Resume`, `Resume`).

---

### 3.2 Thread Planning: Per-Thread Review, Reactive Routing vs. `yield`

- **Single-direction task:** Planner files top-level worker items directly (`parent: null`: `explore` $\to$ `impl` $\to$ `review`). Zero `role: null` roots created (`N = 0` clean).
- **Multi-direction task ($\ge 2$ independent goals, like `t8`):** Planner creates one top-level thread root per multi-step direction (`role: null, parent: null, next: "done"`) and files that direction's steps inside its Subthread (`parent: "<thread_key>"`).
- **Per-thread review:** Each independent thread carries its **own** scoped `reviewer` (`next: {"pass": "done", "fail": null}`) inside that Subthread so fast threads verify and settle without waiting on slow or approval-gated threads. Add a cross-thread integration `reviewer` (`after: ["thread-a", "thread-b"]`) **only** when threads touch shared interfaces/files.
- **Reactive (`next: null`) vs. `yield`:**
  - **Known chain:** Pre-wire `impl` (`next: "review"`) + `staged: true` `review` (`next: {"pass": "done", "fail": null}`).
  - **Multi-step upfront:** Planner may file whole chains/DAGs at once, gating stages with conditional `next` (`reviewer`: `{pass: X, fail: null}`; `explorer`: `{proceed: X, rework: null, stop: null}`). A halted step (see 3.3B) stops only its own branch.
  - **Unknown path / rework (Reactive, Planner never `yield`s threads):** File **only** the known step (`next: null`). Planner finishes its turn (`done`) immediately. When the step stops at `next: null` (or `review` fails), the thread root stays `open` and `on_route_stop` wakes the Planner to append the next step(s) with the **same** `parent: "<thread_key>"`.

  > 补充：built-in `review` 字段 fail 时，harness 先 resume implementer 返工，不唤醒 planner；只有 `max_rounds`（5）用完父项 `blocked`，或顶层 `reviewer` 项 fail 时，才触发 `on_route_stop`。
  - **In-step pause (`yield`):** Used when a single worker needs input before its own form can finish (`implementer` calling `blast bb ask` for human approval, or `chair` running `discussant` rounds). `explorer` and `reviewer` never cross-role `yield` `implementer` items.

  > 补充：现行允许的 yield 还有 `implementer → explorer`；review 不是 yield，而是 implementer 的 `review` role 字段在 report 后自动委派（t101，见 [form-role-fields.md](form-role-fields.md)）。引擎按 `yields_to` 白名单拒绝其他跨角色 yield。

---

### 3.3 Unified Subthread Lifecycle, Wake & Surface-to-Main Rules

#### A. Thread Root Completion & Reopening (`items.py:ready_containers`, `validate_add`)

1. **Stays `open` across reactive stops:** A `role: None` thread root `C` closes (`ready_containers`) **only when** every non-staged child (`parent == C.key`) is `done`/`dropped`, at least one `done` child has `"done"` in `next_chosen` (`branch_returns`), **and** no child of `C` is `blocked` or an unrouted stop (`challenged`, `dead_end`, or `done` with empty `next_chosen` and no sibling `after` consumer).
2. **Reopens on follow-up:** Children with `parent == C.key` may declare `next: "done"` (`validate_add`). If `C` is already `done` and new active steps are added with `parent: C.key` (e.g. after human follow-up discussion), `C` automatically **reopens to `open`** until the new chain reaches `next: "done"` again.
3. **Latest-turn Deliverable, Gmail-style count (`itemThread` 1:1 count):** `otherMsg = discussionBlocks.filter(isMessageBlock).length`; `settledOut` (a turn reply, a plain answer or a report record, or a settled `done`/`blocked` state that is not a still-running latest turn; requires `item.role`) says whether the Deliverable has settled. If `otherMsg === 0`: `outputInThread = false`, `messageCount = 0`; else `outputInThread = settledOut` and `messageCount = otherMsg + (outputInThread ? 1 : 0)`. Thus:
   - A single-pass worker item has `messageCount = 0`; its output is the Deliverable under its Brief, and nested inside a Subtask it renders as a clean self-contained step card. The first follow-up (reply, answer, yielded child, rework turn) turns the output into one more message: the count goes `0 → 2` (other message + output), and the `threadLink` avatars then include the output author.
   - `card.primaryTurn` is always the latest run, so a rework Turn 2 gets the highlighted Deliverable and its own form values, while settled Turn 1 stays in the thread above the follow-up reply and never mixes its headline into Turn 2's card.
   - A `role: None` Subtask root has no Deliverable and no output row (`ItemView` gates it on `!isThreadRoot(item)`; `outputInThread` is false): its child steps and comments *are* its thread entries and its whole count. `_close_containers` records the terminal child's takeaway `summary` on `C`'s `REPORT` purely for Main Timeline / CLI summary projection, alongside rolled-up child `git` diff stats and terminal `verdict`.

#### B. Branch-Level Wake (`unrouted_stops` & `on_route_stop`)

Let `last_dir_start` be the board index of the director's latest non-comment `AGENT_STARTED` (`-1` if never run), and `waited_on` be the union of `after` across non-dropped items.

A worker item `k` whose `parent` is **`None` or an `open` `role: None` thread root** is an **unseen route stop** when its latest terminal `REPORT` / `BLOCKED` is at index `i > last_dir_start` and:
1. `state(k) == "blocked"`, OR
2. `k` is in `challenges(entries)` (`verdict == "fail"`) or `dead_ends(task)` (prefilled `next` resolved to empty), OR
2b. `k` is **halted** (`items.py:is_halted`, mirrors `board.js:isHaltedItem`) and still holds an undropped `after` dependant that its chosen `next` does not name, OR
3. `state(k) == "done"`, `not next_chosen(k)`, and `k not in waited_on`.

When `not idle(state, running)` and `is_directed_task(state)` and the director is not active, `on_route_stop(state)` wakes the director (`why.basis_id` = latest unseen stop record id) if `unrouted_stops` is non-empty, `not over_budget`, and `consecutive_auto_wakes < max_directors`. **Halted** means: `blocked`, `verdict == "fail"`, `recommendation` in (`rework`, `stop`), or an empty `next_chosen` on a prefilled `next`. A chosen `next` of only `done` is not halted. Halting is **branch-scoped**: `after` dependants of a halted item stay unready unless its chosen `next` names them (a failed review routed to `fix` opens `fix`; `merge` waits), while independent parallel branches keep running.

**Staged auto-drop (`items.py:unreachable_staged`, applied in `blackboard._write_items`):** a `staged` item is dropped automatically ("never activated") when an `after` dependency was dropped, or when every item whose prefilled `next` names it has settled (`done`/`dropped`) without choosing it (failed review, rework/stop, unselected branch). A staged item that no prefilled `next` names stays staged, since a later override may still pick it. Dropping an item also drops staged tails reachable only through it (`dependants()`).

While sibling threads remain active, `_check_director_report` permits a summary-only hold `REPORT`; because `last_dir_start > basis_id`, already-seen stops never loop.

#### C. Human Discussion & Surface-to-Main Rules (1 Rule for All Threads)

Every top-level item thread (whether `role: "implementer"` with `yield`/replies or `role: None` with child steps) obeys the exact same Main Timeline ↔ Subthread contract:

| Event | Main Timeline (`#view-thread`) | Subthread (`#<task>/<root_key>`) |
|---|---|---|
| **Routine steps & reactive additions** | 1 root card positioned at earliest run `started_at`; `.msg-replies` bar shows `[E][I] 2 messages · implementer working… ›`. | All child steps, turns, and comments appear in chronological order under `── <n> messages ──`. |
| **`human` card in thread** | Only a clickable icon on the root card (`.msg-ask-ref`: highlighted while open, quiet once answered or dropped by a person); a click opens the direct parent's Subthread at the card. | The card itself, in sequence inside `.th-convo` (a person-dropped one stays). |
| **Active `blocked` agent step in thread** | **Surfaces inline** inside the root card's `.msg-embedded` slot; folds back into Subthread once resolved. | Shown in sequence inside `.th-convo`. |
| **Thread reaches `done`** | Root card `.msg-thread-preview` displays the latest settled takeaway `summary.title`, verdict icon (`✓`), and cumulative thread `diff` (`± N files · +A −D`). | Full history preserved for inspection. |
| **Human speaks on Main Timeline** (`bb msg <task>`) | User message + Planner text answer appear on **Main Timeline**; any follow-up steps dispatched for `<root_key>` use `parent: "<root_key>"` (reopening the thread root on Main Timeline). | New `parent: "<root_key>"` steps append at the bottom of `.th-convo`. |
| **Human speaks inside Subthread** (`bb reply <task>/<root_key>`) | Main Timeline stays quiet (root card updates live status / reply count). | On a `role: None` thread root, `HUMAN_REPLY` wakes `planner` scoped to `<root_key>`; Planner's answer and new `parent: "<root_key>"` steps stay inside `.th-convo`. |

---

### 3.4 Signal-Only Planner Visibility & CLI Nesting

1. **Planner `REPORT` visibility on Main Timeline (`board.js:445`):**
   - **Visible (`logic: false`):** replies to `HUMAN_REPLY`, `--close` reports, `blast bb ask` cards, and `WAKE` turns that post a standalone synthesis/hold `REPORT` with **no** item plumbing (`spawned.length === 0` and no `RETRY`/`DROP`).
   - **Folded as `.is-logic` (`logic: true`, toggleable via `P`):** mechanical `WAKE` turns that dispatched, retried, or dropped items (`spawned.length > 0` or `RETRY`/`DROP` without `--close`), since the thread cards already reflect those updates.
2. **Right Timeline & CLI `blast bb show` (`parent` parity):**
   - Right Timeline (`nestRows`) already indents `parent` threads with collapsible `▾`/`▸` toggles; extend `rowVerdict` to include `recommendation` (`proceed` / `rework` / `stop`) alongside `verdict` (`pass` / `fail`).
   - CLI `blast bb show` (`_items_block`) orders items topologically and indents `parent` children (`  ↳ `) directly under their parent item, and checks `is_directed_task(t)` (matching `models.js:planNext`) before saying the Planner runs next.
