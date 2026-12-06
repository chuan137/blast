# Interactive Planner & Task Drive Mode

Status: Core model implemented on `main` (`t59`, `t64`); §3.3 defines the board-derived event contract for Planner wakeups. Unifies task-level conversation, interactive step-by-step planning, and autonomous driving into one model. Updates [work-item-forms.md](work-item-forms.md) §6.3, [board-messages-events.md](board-messages-events.md), and [item-threads.md](item-threads.md). Implementation plan: [interactive-planner-plan.md](interactive-planner-plan.md). Single-axis `run` (the `auto` setting is deleted), thread-root close/reopen rules, and branch-level `on_route_stop` from [branch-routing-and-waterfall.md](branch-routing-and-waterfall.md) (`t66`) are folded in below.

> **状态说明（t111）**：核心模型已实现，正文不重写。被 t101（[form-role-fields.md](form-role-fields.md)）取代的部分：planner 用 `yield` 做“修复 + 复审”的自适应循环（§3 director 规则、§4）。现行为：planner 的 yield 只剩 `bb ask`；review 由 implementer 的 `review` 字段在 report 后自动委派，fail 时 resume implementer。§3.3 事件契约、yields 计数、`--close RESOLVED` 限制仍有效。

---

## 1. Problem

Blast currently splits how tasks are driven across three conflicting paths, causing real failures on live boards:

1. **`run = running` conflates executing workers with autonomous planning/closing.** You cannot put one `explorer` item on a task, let it run, and stop to inspect its findings: if the task has a planner, `on_idle` immediately spawns `planner@replan` on drain (`handlers.py:169-198`); if it has no planner, `_human_idle` immediately auto-closes the task `RESOLVED` (`handlers.py:236`, seen on `blast/t60.9`).
2. **Human seeding and auto-planning collide.** Adding an item while `planner@init` is running spawns duplicate work (seen on `cc-tasks/t3`, where `coverage` and `explore-retry` measured the same thing in parallel).
3. **No task-level conversation.** Director items are one-shot (`planner@init`, `planner@replan-2`, …), replies on them are refused (`blackboard.py:837`), and the Dashboard's "Message the planner" box is disabled. Steering a task requires either pausing in a race against `on_idle`, pre-filing speculative 4-step waterfalls (`cc-tasks/t6`), or burning Opus replan hops just to yield a `human` question card (`blast/t53`, `blast/t59`).

---

## 2. Core Model (1 Entity = 1 Mental Model)

Every task has **one persistent Director** (default `planner`, or `chair`) backed by a single canonical item (key `planner` or `chair`, created lazily on first use), and **one lifecycle axis** in `settings.json`:

| Setting | Values | Default (`bb declare`) | Controls |
|---|---|---|---|
| `run` | `draft` \| `running` \| `paused` \| `closed` | `draft` (`--running`, alias `--auto`, starts it) | Whether the scheduler executes ready worker items and pending director turns. A `running` task's director is **on duty**. |
| `director` | `planner` \| `chair` \| `none` | `planner` (`bb add --new`: `none`) | Who directs the task. `none`: a person does; ready items and `next` chains run, then the task waits. |

There is no separate `auto` boolean (deleted in `t66`; a legacy `auto` on disk is ignored). A task is **directed** when `run == "running"`, it has no `flow`, and `director != "none"`:

```text
                run = running
               ┌─────────────────────────────────────────────────┐
               │                                                 │
   director = none (Person-directed)                  director = planner (Directed, default)
   - Workers execute ready items and next chains      - Workers execute ready items
   - On drain / block: Wait (never auto-close,        - On start, unseen worker result / stop,
     never auto-replan; ask person what's next)         or over-budget: wake the SAME planner
   - A person's message puts the planner on duty      - On a branch stop while other threads
     (director none -> planner) and starts a turn       run: on_route_stop wakes it at once
   - Person can still bb add / bb resolve directly    - On routes_done, Wait for person to
     with zero planner turns (N = 0 clean)              merge/close (never silently auto-closes)
```

One mental model across CLI, backend, and Dashboard: **the task timeline is a conversation between you and the task's Planner, with dispatched worker items interleaved in chronological order.** `director` only changes whether the harness also triggers the Planner's turns, or only you do.

---

## 3. Rules & Mechanics

### 3.1 Settings and Lifecycle (`core/settings.py`)

| Setting | Type | Default | Notes |
|---|---|---|---|
| `run` | `draft` \| `running` \| `paused` \| `closed` | `draft` | `bb declare` makes a draft (not started, nothing executes). `--running` (alias `--auto`) starts it. A legacy `idle` on disk reads as `draft`. Only `RESOLVE_TASK` enters `closed`. |
| `director` | `"planner"` \| `"chair"` \| `"none"` | `"planner"` | Which director role owns the task's persistent director item; `"none"` means a person directs it. `bb add --new` writes `"none"`; `blast set <task> --director none\|planner` switches. Flow tasks (`flow` set) do not use a director. |

- **Scheduler scope** (`core/items.py`):
  - `is_runnable_task(t)`: `t.get("run") == "running"` — scheduler executes ready worker items, comment turns, and pending director turns.
  - `is_directed_task(t)`: `is_runnable_task(t) and not t.get("flow") and t.get("director") != "none"` — `on_idle` may wake the director on `start`, non-done `drained`, `stuck`, or `over_budget`, and `on_route_stop` on a branch stop (§3.3).
- **Starting a draft** (`blast set --run running`, the dashboard's `▶ Start`): a draft with no work items gets `Wake(start)` from `on_idle` when directed; a draft with items just runs them. A message (`blast bb msg`, the Task Composer) starts a draft (`draft → running`) and puts a `director: none` task (draft or running)'s planner back on duty. There is no one-shot `start_wake`.
- **Standalone chores** (`blast bb add --new "Title" --role R [--running]`, `--auto` an alias): `director: "none"`, the item defaults to `next: "done"`; one worker runs with `0` planner items and `$0.00` planner spend.
- **Legacy settings**: `clean_settings` drops an `auto` key read from disk; `blast set` has no `--auto`.
- Existing `closed` / `paused` semantics are unchanged; a task never goes back to `draft` when its turns finish (`on_idle` / `drained_waiting` handle waiting): `paused` lets in-flight runs finish and starts nothing new; `closed` refuses writes until a person explicitly runs `Resume` / `set --run running`.

### 3.2 One Persistent Director Item (`core/items.py`, `core/blackboard.py`)

Instead of minting `planner@init`, `planner@replan-2`, `planner@unblock-3`, a task has at most **one** director item whose key equals its director role (`planner` or `chair`), created **lazily** on its first trigger:

1. **Person messages the task** (`POST /api/tasks/message`, `blast bb msg <task> "text" [--fresh]`, or `blast bb reply <task>/planner "text"`):
   - Under the task lock, if item `planner` does not yet exist on the board, append `ITEM(key="planner", role=director, title="Planner")` first, then append `HUMAN_REPLY(item="planner", summary=..., fresh=..., refs=...)` in the same atomic write.
   - `planner` transitions to `open` (`ready`, `pending_reply` set) — reusing the exact reply/queue rules of [item-threads.md](item-threads.md):
     - If `planner` is `done` or `blocked`: reopens to `ready`.
     - If `planner` is `running`: queues the message; the next turn starts once the in-flight run ends.
     - If the task is `closed` or `paused`: refused (person must resume first).
   - Resets the task's consecutive autonomous wake counter.
2. **Harness wakes the director on a directed task** (`on_idle` or `on_route_stop` returns `Wake(role, why, final)`):
   - Under the task lock, lazily creates `ITEM(key=role, role=role, title="Planner")` if absent, then appends a `WAKE` message (`kind: "msg"`, `action: "WAKE"`, `item: role`, `author: "blast"`, `why: {kind, blocked, dead_ends, challenged, basis_id}`, `final: bool`, `summary: {"title": "<reason>", "points": []}`).
   - `WAKE` transitions `planner` from `done` to `open` (`ready`) with `wake = why` recorded in `ITEM_UPDATED`. Duplicate wakes with the same `basis_id` are idempotent no-ops.
3. **Director `REPORT` & `YIELD` rules (`_check_director_report`, `yield_items`)**:
   - **Answering a person message (`reply` turn)**: the Planner may:
     - **Discuss only**: `REPORT` with `--summary` + optional `--point` / `--attach` (no `--items`, `--retry`, or `--close`).
     - **Dispatch and hand back**: `REPORT` with `--items` (a single step, or a fixed `next`+`staged` chain such as `impl → review`), `--retry`, or `--drop`. Workers execute under `run = running`; when they finish, `on_idle` returns `Wait` so the task stays open.
     - **Drive an adaptive multi-step loop without closing**: `blast bb yield --items '[...]'` (Blast's existing coroutine primitive). Yielded child items (`parent = planner`) execute under `run = running`; when they settle, the scheduler automatically resumes `planner` with `yield_return` **even when a person directs the task (`director: none`)**. The Planner can inspect results (e.g. a failed review), yield a fix + re-review round (bounded by per-turn `max_yields`), and when satisfied finish with a text-only `REPORT` (no `--close`) summarizing the result → `on_idle` returns `Wait` and the task stays open for the person to review, merge, or close.

  > 已被取代：planner 现在只能 yield `human` 子项（`planner` 的 `yields_to` 是 `(planner, human)`，director 角色子项被 `validate_add` 拒绝），不能 yield 修复 + 复审。自适应循环改走 `report --items` + `next` / `staged`，review 由 implementer 的 `review` 字段自动完成；planner 的 yield 只剩 `ask`。
     - **Ask or close**: `blast bb ask` for a structured decision card, or `REPORT --close` **only when the person asked to close the task** (or the task goal explicitly requested unattended closing).
   - **Answering an autonomous `WAKE` (`why` turn)**: a `drained` / `stuck` wake may end with a summary-only `REPORT` (no new work, no question, no close) stating what the task waits for (`blackboard.py:1765`). A `route_stop` wake may do so only when another worker item (non-director) is running, ready or waiting (`_siblings_active`, `blackboard.py:1766`); otherwise it must advance. The wake is then observed (§3.3 cursor), so the turn does not loop, and the task stays `running` until new input arrives. Advancing means `--items`, `--retry` or `--close` (`blackboard.py:1767`); `--drop` alone is not enough and only counts alongside one of them. A turn may also `yield` / `blast bb ask`. A summary-only `REPORT` only ends the turn; it is not a hold: on `stuck` / `route_stop`, blocked items not retried are still dropped with their dependants by the existing implicit rule (`blackboard.py:1803-1804`), so do not use the text to pretend to keep blocked work for a person. A woken turn still cannot `--close RESOLVED` on its own (next bullet); the final `over_budget` wake must close (below).
   - **Human-confirmed closing (engine rule)**: on a bare `WAKE` turn, `_check_director_report` refuses `REPORT --close RESOLVED` with an `ItemRejected` hint: yield a `blast bb ask` card so the person confirms, or add the next step (a task whose routes all reach `done` parks at `Wait` by itself). `--close RESOLVED` is accepted only when the turn answers a person's `HUMAN_REPLY`, or when a `human` ask card the planner yielded since its last `WAKE` was settled by the person. `BUDGET_LIMITED` and `ABANDONED` stay allowed on a woken turn.
   - **Per-turn `yields` counter**: because `planner` persists across the life of a task, its `yields` count resets on each new `HUMAN_REPLY` or `WAKE` turn so `max_yields` (default 5) bounds one turn's delegation loop rather than permanently capping a long-lived task.
   - **Final wake (`over_budget`)**: must close; on a bare final wake that is `--close BUDGET_LIMITED` (`RESOLVED` needs the person's confirmation, as above).
4. **Session continuity**:
   - The `planner` item resumes its latest Claude session across both human messages and autonomous wakes while within `PLANNER_RESUME_WITHIN` (3600s), unless `fresh: true` was requested or the last run failed.
   - A person's message does **not** count toward `max_attempts` or the autonomous wake cap (`DEFAULT_LIMITS.directors = 10` applies only to consecutive `WAKE`s without an intervening human message).

### 3.3 Scheduler and Planner Coordination (`harness/scheduler.py`, `harness/handlers.py`)

The scheduler is a **level-triggered reconciler for worker items** and an **event-triggered mailbox dispatcher for the Planner**. The Planner is not a resident process: it is one persistent board item and resumable session, run for one bounded turn when it has new input. The board remains the source of truth; the mailbox is derived from its append-only records, not held in scheduler memory.

Two cursors exist and are not unified. The `on_idle` path (drained / stuck) uses `_observed_cursor`: the `AGENT_STARTED` index of the director's latest non-comment run that finished `outcome=ok`; a failed, timed-out or unfinished run does not advance it. A worker `REPORT` / `BLOCKED` after that cursor is new input. The branch path (`on_route_stop` / `unrouted_stops`) still uses `_last_director_start`, the latest non-comment director `AGENT_STARTED` regardless of outcome. Human input after the cursor is new input. A start wake has no prior cursor; an over-budget wake is a finalization exception. On a turn start, the Planner receives the board state through that point. Inputs appended while it runs remain pending for a subsequent turn; they are not lost or treated as already observed.

| Input / condition | Delivery | Result |
|---|---|---|
| Person sends a task-level message to the Planner | `HUMAN_REPLY` makes the director item ready; if it is already running, the reply queues and runs after the active turn | One reply turn; no additional `WAKE` for the same reply |
| Person answers a yielded `human` item | `ready()` resumes the yielding Planner with `yield_return` | One continuation turn; no additional `WAKE` for the same answer |
| New worker `REPORT` / `BLOCKED` makes the task drained or stuck | `on_idle` emits `WAKE` only if the relevant terminal record is newer than the Planner's observation cursor | Planner processes unseen worker evidence |
| New branch stop while other items are still running | `on_route_stop` emits `WAKE` for the unseen stop, keyed by its `basis_id` | Planner routes that branch without waiting for whole-task drain |
| No new input; same drained / stuck state remains | No planner wake | Task waits for a person or for new worker evidence |
| Directed task starts with no work | `on_idle` emits `WAKE(start)` | Planner plans the first step |
| Task exceeds its budget | `on_idle` emits the bounded final `WAKE(over_budget)` | Planner closes with the budget outcome, subject to the existing wake cap |
| All routes explicitly reach `done` | `on_idle` returns `Wait` | Person reviews changes and decides whether to close |
| Director item is blocked | `on_idle` returns `Wait` | Person replies, retries, or drops it |
| Flow task | Existing deterministic `_flow_idle` behavior | Flow progression is unchanged |

Key invariants:
- **A planner turn must be justified by an input not yet observed.** Repeated scans of an unchanged board do not create turns. In particular, a `drained` state caused by the Planner dropping an item is not new worker evidence and must not trigger another planning turn.
- **Every human input has one delivery path.** A task message and a yielded-question answer use their existing ready/resume paths; the idle reconciler must not manufacture a duplicate wake for them. If a message arrives during a live planner turn, it remains queued for the next turn.
- **Wake scope follows input scope.** Dropping one worker item does not pause or hold the whole task; a summary-only `REPORT` while the task waits ends the planner turn and does not keep blocked items (they are dropped unless retried). `run` stays `running`; if there is no new planner input and no runnable work, the task waits for the person.
- **Worker readiness stays level-triggered.** Ready items are still derived from the board on each scan, so crash recovery and dependency scheduling do not depend on an in-memory queue.
- **No task silently auto-closes `RESOLVED` on `routes_done`.** Worktree branches are never merged automatically, so closing is always an explicit decision: a person clicking Close / running `bb resolve`, a `planner --close` requested by the person, or a deterministic `flow`.
- **Person-directed tasks do not get unsolicited planner turns.** A fixed `next` chain runs via the harness and parks at `Wait`; an adaptive loop runs after a person's message via `blast bb yield`.

  > 已被取代：见上文 “Drive an adaptive multi-step loop” 处的标注。现在 person 指挥的任务里，自适应循环靠 director 的 `report --items`，不再靠 `blast bb yield`（yield 只剩 `ask`）。
- **Duplicate notifications are idempotent.** Branch notifications use the terminal record as `basis_id`; each Planner turn's start record defines the board snapshot it is responsible for observing.

#### Branch-level wake (`on_route_stop`, `handlers.unrouted_stops`)

`on_idle` runs only when the whole task is idle, so a slow item or an open approval card on one thread must not stall routing on another. While the task is **not** idle, the scheduler also calls `on_route_stop(state)`:

- An **unseen route stop** is a worker item whose `parent` is `None` or an `open` `role: None` thread root, whose latest terminal `REPORT` / `BLOCKED` lands after the director's latest non-comment `AGENT_STARTED`, and which is `blocked`, a failed review (`challenges`), a dead end (prefilled `next` resolved empty), or `done` with empty `next_chosen` and no item waiting on it (`after`).
- When the task `is_directed_task`, the director is not active, `not over_budget`, and `consecutive_auto_wakes < max_directors`, it returns `Wake(role, why.kind="route_stop", basis_id=<latest stop record>)`. Stops the director has already seen never re-wake it.

#### Thread roots (`role: None`): close and reopen (`items.ready_containers`, `validate_add`)

- A thread root closes **only when** every non-staged child is `done` / `dropped`, at least one `done` child chose `"done"` in `next_chosen`, and no child is `blocked` or an unrouted stop. A reactive `next: null` step or a failed review keeps it `open`, so the planner appends the next steps into the same Subthread.
- Children of a thread root may always declare `next: "done"` (they end their thread). Adding a non-staged child under a `done` thread root **reopens** it to `open` until the new chain reaches `done` again.
- On close, the root's `REPORT` rolls up the terminal child's takeaway `summary`, the summed child diff stats, and the terminal `verdict`.

### 3.4 Incremental Planning Policy (`prompts/planner/ROLE.md`, `/blast` `SKILL.md`)

Both the headless Planner and interactive agents using `/blast` follow one rule:

- **File only the step(s) whose inputs are already known.** For a feature or investigation, file the first unblocked step (typically one `explorer` or spike) and omit `next`. Do not pre-file speculative downstream chains (`explorer → human → implementer → reviewer`) whose goals depend on the first step's result.
- **One phase at a time.** When a goal spans several phases (a multi-phase plan doc, or "Phase 1 → 4"), the Planner files and drives only the current phase (its implement → review steps), reports back, and plans the next phase only after the current one has passed; it never pre-files every phase up front. This is the planner's default policy in `prompts/planner/ROLE.md`: a task prompt does not need to ask for it.
- **Flat for one goal, threads for several.** A single-goal task stays flat (`parent: null` steps, zero thread roots). For ≥ 2 independent multi-step directions, the Planner adds one `role: null, next: "done"` thread root per direction, files its steps with `parent: "<thread_key>"`, and gives each thread its own scoped `reviewer` (`next: {"pass": "done", "fail": null}`); a cross-thread `reviewer` (`after` both roots) is added only when threads share interfaces/files.
- **Reactive `next: null`, not `yield`.** For unknown paths or rework the Planner files only the known step (always omitting `next` on `explorer` steps) and ends its turn; it never `yield`s thread steps. When the step stops, `on_route_stop` wakes it and it appends follow-ups with the same `parent`. Workers `yield` only for in-step needs of their own role; `explorer` / `reviewer` never `yield` `implementer` items (`prompts/WORKER.md`).

  > 补充：yield 目标受角色的 `yields_to` 白名单限制（chair → discussant、implementer → explorer、`bb ask` → human；未写时默认 `(自己, human)`），review 由 implementer 的 `review` role 字段自动驱动，见 [form-role-fields.md](form-role-fields.md)。
- **Park cleanly on terminal review; ask only on real design choices.** On a final phase's terminal `reviewer`, the Planner sets `"next": {"pass": "done", "fail": null}` so passing parks at `Wait` (`routes_done`) and surfaces the `ChangesCard` (`Review` / `Commit` / `Merge` / `Close`) without an extra Planner turn. `blast bb ask` is reserved for genuine design/product decisions—never `"done? merge? commit?"`. Closing `RESOLVED` remains human-confirmed: the engine refuses `--close RESOLVED` on a bare `WAKE` turn (§3.2), while `blast bb commit` / `blast bb merge` run only when explicitly requested by the user.
- **Sync `/blast` skill CLI syntax.** Update `.claude/skills/blast/SKILL.md` and `blast/skills/blast/SKILL.md` to drop removed flags (`--handoff`, `--payload`, `--target`, `--kind manual`, `bb hold|release`) and document `--goal`, `--constraint`, `--ref`, `--attach`, `blast bb msg`, single-axis `run` (`declare --running`, `bb add --new ... --running`), and `blast set --director none|planner`.

### 3.4a Decision materials in the planner prompt (`agents/prompting.py: decision_materials`)

The planner's first prompt carries what the wake rests on, so it does not spend turns on `blast bb show` / `blast bb ref`. Chain: `Scheduler._start_item` → `item_work(read_ref=, task_id=)` → `work["materials"]` → `director_prompt` / `_director_reply_prompt` → an untrusted `<decision_materials>` section.

- **Which items:** the items the wake names (stopped, blocked, dead-end, failed-review) plus the items that REPORTed or were BLOCKED since the planner's observation cursor (`changed`; the t94 cursor `core.items.observed_cursor`: start of the last non-comment run that finished `ok` — a failed, timed-out or open run and comment turns do not advance it), newest `MATERIAL_ITEMS = 6`. Resume therefore adds only what is new since the last turn; nothing is repeated.
- **What per item:** the latest REPORT in full (a retried item shows its newest REPORT), form fields, the text of file-typed fields and attached `file` refs, the diff index (`diff: refs/<task>/<key>.diff (N files, +a/-b)`, never the diff body) and the tests line.
- **Bounds (chars):** item `3000`, one file `1500`, total `12000`. A cut says `[truncated: N of M chars; full text: \`blast bb ref <ref>\`]`; items past the total are listed with their `blast bb ref`.
- **Safety:** read-only and this task only. A ref outside `refs/<this task>/`, a `..` path, a missing or unreadable file is named in the prompt and never read or raised. No new permission, tool or write path; the read tools in the prompt stay as the fallback.

| Figure | Value | Status |
|---|---|---|
| Prompt size, drained wake, 1 REPORT + 1000-char attached file | 1139 → 3579 chars (without → with materials) | **Measured** (`tests/test_planner_materials.py::test_prompt_size_before_after_is_recorded`) |
| Fewer planner turns / tool calls and lower cost per wake | not measured | **Target** (needs a real-model run; none was made) |

### 3.5 Cross-View Consistency (Main Timeline, Subthread, Right Timeline, CLI)

| Surface | Worker items (`explore`, `impl`, `review`, `human`) | Persistent `planner` item |
|---|---|---|
| **Main Timeline** | One `StoryBlock` card per item (`Input` + `↳ Output`, click opens Subthread); when `drained_waiting`, a collapsible `ChangesCard` (`Review` / `Commit` / `Merge` / `Close`) sits at the end of the stream. | Each turn (`HUMAN_REPLY` or `WAKE` → `REPORT`) renders **chronologically inline** in the main stream, interleaved between worker cards. |
| **Docked Composer (`#item-dock`)** | When an item thread is open, `#item-dock` holds that item's `Composer`. | On the Main Timeline, `#item-dock` holds the live **Task Composer** ("Message planner…", `@item` / `[[ref]]` completion, `Send`) with one `run` control (`▶ Start` / `⏸ Pause` / `▶ Resume` / `Resume`) in its footer row. The scrolling `PlannerBox` card is deleted. See §3.6. |
| **Right Timeline tab** | Listed as deliverable steps; `.rt-summary` counts **worker items only** (`2/2 done`). | Not counted in work-item progress; planner cost is included in task spend total. |
| **CLI `blast bb show <task>`** | Worker item table + inline chronological stream. | Planner messages (`HUMAN_REPLY` / `WAKE` / `REPORT`) print in chronological order; `next:` line tells the user how to message the planner (`blast bb msg`), switch `--director none|planner`, or `bb resolve`; it says the planner runs next only when `is_directed_task`. Items order topologically, `parent` children indented (`  ↳ `) under their root. |
| **CLI `blast bb ls`** | Lists blocked / `human`-ask items first. | Person-directed tasks (`director: none`) with drained items (at least 1 done worker item, 0 open) show a `waiting on you` hint (`all items done — next step or close`) so finished interactive tasks never vanish silently. |

**Planner turns and their prompts.**

- A Planner card on the Main Timeline opens `#<task>/<planner key>` at its turn: that turn is scrolled to, unfolded and flashed. A reply card (`REPORT`) points at the turn that wrote it; a person's message (`HUMAN_REPLY`) at the next turn. When no such turn is drawn (the message still waits for one), the thread just opens.
- In an item thread (planner and worker items alike), every turn that recorded a `prompt_ref` has a `prompt` link that opens that snapshot in the file panel.
- The right panel's `Input` names each prompt snapshot `turn N · HH:MM`, numbered as in the thread; a comment turn's prompt is `comment · HH:MM`.

### 3.6 Docked Task Composer & Play/Pause Drive Control (`#item-dock`, `composer.js`)

The scrolling `PlannerBox` card inside `#view-thread` is **deleted**. Instead, the Main Timeline reuses `#item-dock` — the exact same docked bottom slot that `#view-item` already uses — so **Center = Conversation + Action** (always reachable without scrolling) and **Right (`#right-inspector`) = Read-only Context & Evidence** (`Timeline`, `Files`, `Changes`).

Inside `#item-dock`, one `run` control sits in the composer footer row beside `Send` (`taskDockModel`, `lib/thread.js`): one button per `run` state.

| Task state | Footer status | Drive button (`POST /api/tasks/config`) | Composer input |
|---|---|---|---|
| **Draft** (`run: draft`) | `Draft · not started` | **`▶ Start`** (`{ state: 'start' }`) | Active (`Message planner… (a message starts the task)`) |
| **Running, directed** (`run: running`) | `Planner · on duty` | **`⏸ Pause`** (`{ state: 'pause' }`) | Active (`Message planner… (queues after current turn)`) |
| **Running, person-directed** (`director: none`) | `Running · you direct it` | **`⏸ Pause`** (`{ state: 'pause' }`) | Active (`Message planner… (@item, [[ref]])`) |
| **Paused** (`run: paused`) | `Paused · nothing new starts` | **`▶ Resume`** (`{ state: 'resume' }`) | Hidden (resume first) |
| **Closed** (`run: closed`) | `Closed · <OUTCOME>` | **`Resume`** (`{ state: 'resume' }`) | Hidden (resume first) |

When all active worker items finish (`drained_waiting`), a collapsible **`ChangesCard`** (`stream.js`) renders at the end of the Main Timeline stream above the dock (`Review` / `Commit` / `Merge` / `Close`), rather than inside `#item-dock`:

```text
End of Main Timeline stream (only when drained_waiting):
┌─────────────────────────────────────────────────────────────────────────┐
│ ✓ Ready to merge · 3 files +120 −15       [Review] [Commit] [Merge] [Close] │
└─────────────────────────────────────────────────────────────────────────┘

Docked at #item-dock — Running, directed (`run: running`):
┌─────────────────────────────────────────────────────────────────────────┐
│ ┌─────────────────────────────────────────────────────────────────────┐ │
│ │ Message planner… (@item, [[ref]])                                   │ │
│ └─────────────────────────────────────────────────────────────────────┘ │
│ Planner · on duty · [⏸ Pause]                                    [Send] │
└─────────────────────────────────────────────────────────────────────────┘
```

- **Director selector (`planner` / `chair` / `none`)** stays on the task Settings page rather than cluttering every task's composer bar.
- **The harness never changes `run` or `director` behind the user's back** (except a message putting a `director: none` task's planner on duty); when `routes_done` parks at `Wait`, the `ChangesCard` appears at the end of the stream and the user chooses to `Commit` / `Merge` / `Close`, message the Planner, or `⏸ Pause`.

---

## 4. Scenarios & `N = 0` Walkthroughs

### Scenario 1: Person-directed step-by-step feature (`t60`-style, `director: none`)
1. User runs `blast bb declare "Per-project skills" --goal "..." --worktree`, then `blast set t60 --director none --run running` → `run: running`, the planner off duty. Timeline is empty; Task Composer is live; `0` planner items created (`N = 0` clean).
2. User runs `blast bb add t60 "Map isolation" --role explorer --key explore`.
3. `explore` runs and posts `REPORT`. All items are now done.
4. `on_idle` sees a person-directed task → returns `Wait`. Task stays open; Dashboard shows *"All steps finished — tell planner what's next, or close"*.
5. User types in Task Composer: *"Looks solid. Let's use `project.json` `skills: [...]` with `skillOverrides: off`. Add the implementer step."* The message creates `planner` and puts it on duty (`director: none → planner`).
6. `planner` reads `@explore` and writes a `REPORT` adding `impl` and a staged `review` (`next: {pass: done, fail: null}`). `impl` starts immediately because `run = running`.
7. After `review` passes, `routes_done` → `Wait`. User reviews diff in Changes tab, then types *"Merge and close"* (or merges and clicks Close).

### Scenario 2: Multi-step driving
- **Fixed chain:** User types *"Implement option B and review it, then stop."* Planner calls `blast bb report --items '[impl (next: review), review (staged: true, next: {pass: done, fail: null})]'`. Harness executes `impl → review`; a pass parks at `Wait` (`routes_done`), a fail wakes the planner (`route_stop`) to file a fix.
- **Independent directions (`t8`-style):** User asks for three unrelated fixes. Planner adds three `role: null, next: "done"` thread roots, each with its own `explore` (no `next`). When one thread's `explore` stops while the others still run, `on_route_stop` wakes the planner, which appends `impl → review` with that thread's `parent`; a fast thread settles (and closes its root) without waiting on a slow or approval-gated one.

### Scenario 3: Pure discussion turn (`0` items added)
- User messages Planner: *"Compare option A vs B from `@explore` before we code anything."*
- Planner replies with `blast bb report --summary "Option B avoids..." --point "..."` (no `--items`).
- Main Timeline shows User message → Planner reply with no empty "Items" box; task remains open and waiting for User.

### Scenario 4: Handing a person-directed task to the planner mid-task
- User finishes exploring by hand and runs `blast set t60 --director planner` (or just messages the planner).
- Because items are drained (not `routes_done`), `on_idle` writes `WAKE(kind="drained")` on `planner`. The Planner drives implementation + review; once `routes_done` is reached, `on_idle` returns `Wait` so the user reviews/merges and closes. `--director none` stops the next wakeup while letting the active worker finish.

### Scenario 5: Pure manual CLI task (`N = 0` planner turns)
- User runs `blast bb add --new "Fix README" --role implementer --running` (`director: none`), worker finishes (`Wait`), user runs `blast bb resolve t61 --summary "Fixed"`.
- `planner` item is never created; `$0.00` planner spend; Right Timeline shows `1/1 done`.

### Scenario 6: Stop one work item and wait for direction
- The Planner receives *"Don't implement yet"* and drops `impl`; a dependent `review` is also dropped because it cannot run without `impl`.
- The task is now drained, but there is no worker result newer than the Planner turn that made this change. Repeated scheduler scans return `Wait`; they do not wake the Planner just because the board remains drained.
- `run` stays `running`; this is not a task-level pause or hold. The user can message the Planner with the next instruction, and that reply starts a turn through the normal `HUMAN_REPLY` path.
- If another worker later reports new evidence, that new record can wake the Planner even though the task was already drained.

---

## 5. Explicit Simplifications & Deletions

- **Delete `_human_idle`** in `blast/harness/handlers.py` — replaced by the person-directed column of `on_idle` (no silent auto-close).
- **Delete `director_key` minting (`planner@init`, `planner@replan-2`, …)** in `blast/harness/handlers.py` for new tasks — replaced by the single canonical key `role` (`planner` / `chair`) + `WAKE`.
- **Delete director-reply refusal** in `blast/core/blackboard.py:837-839` — messaging `planner` is now a first-class `HUMAN_REPLY`.
- **Delete `is_auto_task` conflation** across `blast/core/items.py`, `blast/harness/scheduler.py`, `blast/cli/__init__.py`, and `blast/static/app/` — replace with `is_runnable_task` (`run == "running"`) and `is_directed_task` (running, no flow, `director != "none"`).
- **Delete the `auto` setting** (`t66`): `settings.json`, `blast set --auto`, the dashboard's `▶ Auto` / `⏸ Pause auto`, and the one-shot `start_wake`; `declare --auto` / `add --new --auto` remain CLI aliases of `--running`.
- **Delete the scrolling `PlannerBox` card** (`blast/static/app/stream.js`, `plannerBoxModel`, and `blocks.add('planner-box', ...)` in `dashboard.html:2008`), including its disabled "Message the planner" placeholder, "No planner · escalates directly to you" branch, and inline role `<select>` — replaced by the docked `#item-dock` Task Composer (§3.6).
- **Delete stale CLI flags** (`--handoff`, `--payload`, `--target`, `--kind manual`, `bb hold|release`) and full-chain pre-filing examples from `.claude/skills/blast/SKILL.md` and `.agents/skills/blast/SKILL.md`.
