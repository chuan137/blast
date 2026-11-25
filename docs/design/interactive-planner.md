# Interactive Planner & Task Drive Mode

Status: proposed. Unifies task-level conversation, interactive step-by-step planning, and autonomous driving into one model. Updates [work-item-forms.md](work-item-forms.md) §6.3, [board-messages-events.md](board-messages-events.md), and [item-threads.md](item-threads.md). Implementation plan: [interactive-planner-plan.md](interactive-planner-plan.md).

---

## 1. Problem

Blast currently splits how tasks are driven across three conflicting paths, causing real failures on live boards:

1. **`run = running` conflates executing workers with autonomous planning/closing.** You cannot put one `explorer` item on a task, let it run, and stop to inspect its findings: if the task has a planner, `on_idle` immediately spawns `planner@replan` on drain (`handlers.py:169-198`); if it has no planner, `_human_idle` immediately auto-closes the task `RESOLVED` (`handlers.py:236`, seen on `blast/t60.9`).
2. **Human seeding and auto-planning collide.** Adding an item while `planner@init` is running spawns duplicate work (seen on `cc-tasks/t3`, where `coverage` and `explore-retry` measured the same thing in parallel).
3. **No task-level conversation.** Director items are one-shot (`planner@init`, `planner@replan-2`, …), replies on them are refused (`blackboard.py:837`), and the Dashboard's "Message the planner" box is disabled. Steering a task requires either pausing in a race against `on_idle`, pre-filing speculative 4-step waterfalls (`cc-tasks/t6`), or burning Opus replan hops just to yield a `human` question card (`blast/t53`, `blast/t59`).

---

## 2. Core Model (1 Entity = 1 Mental Model)

Every task has **one persistent Director** (default `planner`, or `chair`) backed by a single canonical item (key `planner` or `chair`, created lazily on first use), and **two orthogonal settings** in `settings.json`:

| Axis | Values | Default (`bb declare`) | Controls |
|---|---|---|---|
| `run` | `draft` \| `running` \| `paused` \| `closed` | `draft` (`--running` or `--auto` start it) | Whether the scheduler executes ready worker items and pending director turns. |
| `auto` | `false` \| `true` | `false` (`--auto` for `true`) | Whether `on_idle` automatically wakes the director when items start, drain, or block. |

```text
                run = running
               ┌─────────────────────────────────────────────────┐
               │                                                 │
   auto = false (Interactive, default)                auto = true (Autonomous)
   - Workers execute ready items                      - Workers execute ready items
   - On drain / block: Wait (never auto-close,        - On start / drain (non-done) / stuck:
     never auto-replan; ask person what's next)         on_idle wakes the SAME planner
   - Person messages planner -> planner resumes       - Planner adds next step(s) or yields
     session, discusses, adds items (or yields          ask cards; on routes_done, Wait for
     a multi-step drive loop), reports back             person to merge/close (never silently
     without closing unless asked                       auto-closes behind the user's back)
   - Person can still bb add / bb resolve directly    - Person can still message planner or
     with zero planner turns (N = 0 clean)              flip auto = false at any time
```

One mental model across CLI, backend, and Dashboard: **the task timeline is a conversation between you and the task's Planner, with dispatched worker items interleaved in chronological order.** Toggling `auto` only changes who triggers the Planner's next turn — you or the harness.

---

## 3. Rules & Mechanics

### 3.1 Settings and Lifecycle (`core/settings.py`)

| Setting | Type | Default | Notes |
|---|---|---|---|
| `run` | `draft` \| `running` \| `paused` \| `closed` | `draft` | `bb declare` makes a draft (not started, nothing executes). `--running` starts it with `auto: false`; `--auto` starts it with `auto: true`. A legacy `idle` on disk reads as `draft`. Only `RESOLVE_TASK` enters `closed`. |
| `auto` | `bool` | `false` | `--auto` sets `auto: true`. Toggleable at any time via `blast set <task> --auto on\|off` or Dashboard toggle. |
| `director` | `"planner"` \| `"chair"` | `"planner"` | Which director role owns the task's persistent director item. Flow tasks (`flow` set) do not use a director. |

- **Scheduler scope**: replaces `is_auto_task(t)` with two explicit predicates:
  - `is_runnable_task(t)`: `t.get("run") == "running"` — scheduler executes ready worker items, comment turns, and pending director turns.
  - `is_auto_driven(t)`: `t.get("run") == "running" and bool(t.get("auto"))` — `on_idle` may autonomously wake the director on `start`, non-done `drained`, `stuck`, or `over_budget`.
- **Starting a draft** (`blast set --run running`, the dashboard's Start): `auto` stays `false`. A draft with no work items (no flow, director not `none`) gets one `WAKE(kind=start)` on its director, so the planner takes one step and then waits (`on_idle` returns `Wait`); a draft with items just runs them. A message (`blast bb msg`, the Task Composer) starts a draft with `auto: false`; `--auto on` / the dashboard's Auto starts it with `auto: true` (`on_idle` wakes the planner itself).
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
2. **Harness wakes the director in `auto: true` mode** (`on_idle` returns `Wake(role, why, final)`):
   - Under the task lock, lazily creates `ITEM(key=role, role=role, title="Planner")` if absent, then appends a `WAKE` message (`kind: "msg"`, `action: "WAKE"`, `item: role`, `author: "blast"`, `why: {kind, blocked, dead_ends, challenged, basis_id}`, `final: bool`, `summary: {"title": "<reason>", "points": []}`).
   - `WAKE` transitions `planner` from `done` to `open` (`ready`) with `wake = why` recorded in `ITEM_UPDATED`. Duplicate wakes with the same `basis_id` are idempotent no-ops.
3. **Director `REPORT` & `YIELD` rules (`_check_director_report`, `yield_items`)**:
   - **Answering a person message (`reply` turn)**: the Planner may:
     - **Discuss only**: `REPORT` with `--summary` + optional `--point` / `--attach` (no `--items`, `--retry`, or `--close`).
     - **Dispatch and hand back**: `REPORT` with `--items` (a single step, or a fixed `next`+`staged` chain such as `impl → review`), `--retry`, or `--drop`. Workers execute under `run = running`; when they finish, `on_idle` returns `Wait` so the task stays open.
     - **Drive an adaptive multi-step loop without closing**: `blast bb yield --items '[...]'` (Blast's existing coroutine primitive). Yielded child items (`parent = planner`) execute under `run = running`; when they settle, the scheduler automatically resumes `planner` with `yield_return` **even when `auto: false`**. The Planner can inspect results (e.g. a failed review), yield a fix + re-review round (bounded by per-turn `max_yields`), and when satisfied finish with a text-only `REPORT` (no `--close`) summarizing the result → `on_idle` returns `Wait` and the task stays open for the person to review, merge, or close.
     - **Ask or close**: `blast bb ask` for a structured decision card, or `REPORT --close` **only when the person asked to close the task** (or the task goal explicitly requested unattended closing).
   - **Answering an autonomous `WAKE` (`why` turn)**: must carry `--items`, `--retry`, `--close`, or `yield` / `blast bb ask`, so an autonomous planner cannot spin without advancing the task.
   - **Human-confirmed closing (engine rule)**: on a bare `WAKE` turn, `_check_director_report` refuses `REPORT --close RESOLVED` with an `ItemRejected` hint: yield a `blast bb ask` card so the person confirms, or add the next step (a task whose routes all reach `done` parks at `Wait` by itself). `--close RESOLVED` is accepted only when the turn answers a person's `HUMAN_REPLY`, or when a `human` ask card the planner yielded since its last `WAKE` was settled by the person. `BUDGET_LIMITED` and `ABANDONED` stay allowed on a woken turn.
   - **Per-turn `yields` counter**: because `planner` persists across the life of a task, its `yields` count resets on each new `HUMAN_REPLY` or `WAKE` turn so `max_yields` (default 5) bounds one turn's delegation loop rather than permanently capping a long-lived task.
   - **Final wake (`over_budget`)**: must close; on a bare final wake that is `--close BUDGET_LIMITED` (`RESOLVED` needs the person's confirmation, as above).
4. **Session continuity**:
   - The `planner` item resumes its latest Claude session across both human messages and autonomous wakes while within `PLANNER_RESUME_WITHIN` (3600s), unless `fresh: true` was requested or the last run failed.
   - A person's message does **not** count toward `max_attempts` or the autonomous wake cap (`DEFAULT_LIMITS.directors = 10` applies only to consecutive `WAKE`s without an intervening human message).

### 3.3 Unified `on_idle` Table (`harness/handlers.py`)

`on_idle` handles all tasks in one table; `_human_idle` is deleted.

| `why.kind` | `flow` task | `auto: false` (Interactive) | `auto: true` (Autonomous) |
|---|---|---|---|
| `over_budget` | `Close(BUDGET_LIMITED)` | `Wait("Task reached cost cap; raise budget or close.")` | `Wake(role, over_budget, final=True)` (or `Close(BUDGET_LIMITED)` at wake cap) |
| director `blocked` | — | `Wait("Director blocked; reply, retry, or drop.")` | `Wait("Director blocked; reply, retry, or drop.")` |
| `stuck` (blocked worker or `dead_ends` or standing `challenges`) | `Wait` | `Wait("Blocked / needs decision; message planner or retry/drop.")` | `Wake(role, stuck)` |
| `drained` and `routes_done` (explicit `next: "done"`, no `dead_ends`/`challenges`) | next flow step or `Close(RESOLVED)` | `Wait("All items done; review changes and close or add next step.")` | `Wait("All routes finished; review changes and close or add next step.")` |
| `drained` (items done/dropped, no explicit `done`) | next flow step or `Close(RESOLVED)` | `Wait("All items done; message planner for next step or close.")` | `Wake(role, drained)` |
| `start` (no items yet) | first flow items | `Wait("Ready; add an item or message planner to start.")` | `Wake(role, start)` |

Key invariants:
- **Neither `auto: false` nor `auto: true` silently auto-closes a task `RESOLVED` on `routes_done`.** Worktree branches are never merged automatically, so closing is always an explicit decision: a person clicking Close / running `bb resolve`, a `planner --close` requested by the person, or a deterministic `flow`.
- **`auto: false` never auto-wakes the planner on `on_idle`**, yet still supports multi-step driving on demand: a fixed `next` chain runs via the harness and parks at `Wait`, and an adaptive multi-step loop (`impl → review → fix`) runs via `planner` calling `blast bb yield` and reporting back without `--close`.
- **`auto: true` auto-wakes the planner on `start`, non-done `drained`, `stuck`, and `over_budget`**, and parks at `Wait` once `routes_done` is reached (zero extra Opus cost just to ask "are we done?").

### 3.4 Incremental Planning Policy (`prompts/planner/step.md`, `/blast` `SKILL.md`)

Both the headless Planner and interactive agents using `/blast` follow one rule:

- **File only the step(s) whose inputs are already known.** For a feature or investigation, file the first unblocked step (typically one `explorer` or spike) and omit `next`. Do not pre-file speculative downstream chains (`explorer → human → implementer → reviewer`) whose goals depend on the first step's result.
- **One phase at a time.** When a goal spans several phases (a multi-phase plan doc, or "Phase 1 → 4"), the Planner files and drives only the current phase (its implement → review steps), reports back, and plans the next phase only after the current one has passed; it never pre-files every phase up front. This is the planner's default policy in `prompts/planner/step.md`: a task prompt does not need to ask for it.
- **Ask before closing or branching when judgement is needed.** In `auto: true` mode, when an exploration completes or when implementation finishes with unmerged worktree changes, the Planner yields a `blast bb ask` decision card (options + recommendation, or "done? merge branch? next step?"). Closing `RESOLVED` is always human-confirmed: the engine refuses it on a bare `WAKE` turn (§3.2), so the default is to ask, and `step.md` teaches it as the default, not as something a task prompt must request.
- **Sync `/blast` skill CLI syntax.** Update `.claude/skills/blast/SKILL.md` and `.agents/skills/blast/SKILL.md` to drop removed flags (`--handoff`, `--payload`, `--target`, `--kind manual`, `bb hold|release`) and document `--goal`, `--constraint`, `--ref`, `--attach`, `blast bb msg`, and `blast set --auto on|off`.

### 3.5 Cross-View Consistency (Main Timeline, Subthread, Right Timeline, CLI)

| Surface | Worker items (`explore`, `impl`, `review`, `human`) | Persistent `planner` item |
|---|---|---|
| **Main Timeline** | One `StoryBlock` card per item (`Input` + `↳ Output`, click opens Subthread) | Each turn (`HUMAN_REPLY` or `WAKE` → `REPORT`) renders **chronologically inline** in the main stream, interleaved between worker cards. |
| **Docked Composer (`#item-dock`)** | When an item thread is open, `#item-dock` holds that item's `Composer`. | On the Main Timeline, `#item-dock` holds the live **Task Composer** ("Message planner…", `@item` / `[[ref]]` completion, `Send`) with the play/pause drive control (`▶ Auto` / `⏸ Pause auto` / `▶ Resume`, plus `Pause` when active and `Close` when drained) in its footer row. The scrolling `PlannerBox` card is deleted. See §3.6. |
| **Right Timeline tab** | Listed as deliverable steps; `.rt-summary` counts **worker items only** (`2/2 done`). | Not counted in work-item progress; planner cost is included in task spend total. |
| **CLI `blast bb show <task>`** | Worker item table + inline chronological stream. | Planner messages (`HUMAN_REPLY` / `WAKE` / `REPORT`) print in chronological order; `next:` line tells the user how to message the planner (`blast bb msg`), toggle `--auto`, or `bb resolve`. |
| **CLI `blast bb ls`** | Lists blocked / `human`-ask items first. | Tasks with `auto: false` and drained items (at least 1 done worker item, 0 open) show a `waiting on you` hint (`all items done — next step or close`) so finished interactive tasks never vanish silently. |

### 3.6 Docked Task Composer & Play/Pause Drive Control (`#item-dock`, `composer.js`)

The scrolling `PlannerBox` card inside `#view-thread` is **deleted**. Instead, the Main Timeline reuses `#item-dock` — the exact same docked bottom slot that `#view-item` already uses — so **Center = Conversation + Action** (always reachable without scrolling) and **Right (`#right-inspector`) = Read-only Context & Evidence** (`Timeline`, `Files`, `Changes`).

Inside `#item-dock`, one play/pause drive control sits in the composer footer row beside `Send`:

| Task state | Footer status | Primary buttons (`POST /api/tasks/config`) | Composer input |
|---|---|---|---|
| **Interactive** (`run: running, auto: false`) | `Planner · Interactive` *(plus drained strip above when all worker items are done)* | **`▶ Auto`** (`{ auto: true }`) · **`Pause`** (`{ state: 'pause' }`, shown only when ≥1 item is running/ready/waiting) · **`Close`** (in drained strip) | Active (`Message planner…`) |
| **Auto-flowing** (`run: running, auto: true`) | `Planner · Auto driving` | **`⏸ Pause auto`** (`{ auto: false }`: in-flight run finishes cleanly, returns to Interactive) | Active (`Message planner… (queues after current turn)`) |
| **Paused** (`run: paused`) | `Paused · nothing new starts` | **`▶ Resume`** (`{ state: 'resume', auto: false }`) · **`▶ Auto`** (`{ state: 'resume', auto: true }`) | Hidden (resume first) |
| **Closed** (`run: closed`) | `Closed · <OUTCOME>` | **`Resume`** (`{ state: 'resume', auto: false }`) | Hidden (resume first) |

```text
Docked at #item-dock — Interactive (default, shown when drained with unmerged changes):
┌─────────────────────────────────────────────────────────────────────────┐
│ All steps finished · +120 −15 (unmerged)       [Review changes] [Close] │ ← only when drained
│ ┌─────────────────────────────────────────────────────────────────────┐ │
│ │ Message planner… (@item, [[ref]])                                   │ │
│ └─────────────────────────────────────────────────────────────────────┘ │
│ Planner · Interactive · [▶ Auto]  [Pause*]                       [Send] │
└─────────────────────────────────────────────────────────────────────────┘

Docked at #item-dock — Auto-flowing (after clicking ▶ Auto):
┌─────────────────────────────────────────────────────────────────────────┐
│ ┌─────────────────────────────────────────────────────────────────────┐ │
│ │ Message planner… (queues after current turn)                        │ │
│ └─────────────────────────────────────────────────────────────────────┘ │
│ Planner · Auto driving · [⏸ Pause auto]                          [Send] │
└─────────────────────────────────────────────────────────────────────────┘
```

- **Director role selector (`planner` / `chair`)** stays on the task Settings page rather than cluttering every task's composer bar.
- **`auto` is strictly person-controlled**: the harness never silently flips `auto` off or on behind the user's back; when `routes_done` parks at `Wait`, the drained strip appears above the composer and the user chooses to `Close`, message the Planner, or click `⏸ Pause auto`.

---

## 4. Scenarios & `N = 0` Walkthroughs

### Scenario 1: Interactive step-by-step feature (`t60`-style, default `auto: false`)
1. User runs `blast bb declare "Per-project skills" --goal "..." --worktree` → `run: running, auto: false`. Timeline is empty; Task Composer is live; `0` planner items created (`N = 0` clean).
2. User either types in Task Composer *"Map how agent runs are isolated and test skillOverrides"* (lazily creates `planner`, which replies and adds `explore`) **or** directly runs `blast bb add t60 "Map isolation" --role explorer --key explore`.
3. `explore` runs and posts `REPORT`. All items are now done.
4. `on_idle` sees `auto: false` → returns `Wait`. Task stays open; Dashboard shows *"All steps finished — tell planner what's next, or close"*.
5. User types in Task Composer: *"Looks solid. Let's use `project.json` `skills: [...]` with `skillOverrides: off`. Add the implementer step."*
6. `planner` resumes its session, reads `@explore`, and writes a `REPORT` adding `impl` (and optionally `review` only if asked). `impl` starts immediately because `run = running`.
7. After `impl` finishes, `on_idle` again returns `Wait`. User reviews diff in Changes tab, then types *"Merge and close"* (or merges and clicks Close).

### Scenario 2: Asking the Planner to drive multiple steps without closing (`auto: false`)
- **Fixed chain:** User types *"Implement option B and review it, then stop."* Planner calls `blast bb report --items '[impl (next: review), review (staged: true, next: {pass: done, fail: null})]'`. Harness executes `impl → review`, then `on_idle` returns `Wait` (pass or fail) — task stays open.
- **Adaptive loop (fix on review failure):** User types *"Drive implementation, review, and any needed fixes until review passes — report back to me without closing."* Planner calls `blast bb yield --items '[planner/impl (next: planner/review), planner/review (staged: true)]'`. When children finish, `planner` resumes automatically with `yield_return` (even with `auto: false`), yields a fix round if `verdict == "fail"`, and once passing writes a text-only `REPORT` summarizing the diff without `--close` → `on_idle` returns `Wait`, task stays open for merge & close.

### Scenario 3: Pure discussion turn (`0` items added)
- User messages Planner: *"Compare option A vs B from `@explore` before we code anything."*
- Planner replies with `blast bb report --summary "Option B avoids..." --point "..."` (no `--items`).
- Main Timeline shows User message → Planner reply with no empty "Items" box; task remains open and waiting for User.

### Scenario 4: Handing off to `auto: true` mid-task
- User finishes exploring interactively, decides on the design, flips **Auto: On** (`blast set t60 --auto on`).
- Because items are drained (not `routes_done`), `on_idle` immediately writes `WAKE(kind="drained")` on `planner`. The same Planner session resumes and drives implementation + review autonomously; once `routes_done` is reached, `on_idle` returns `Wait` so the user reviews/merges and closes. Flipping **Auto: Off** stops the next wakeup while letting the active worker finish.

### Scenario 5: Pure manual CLI task (`N = 0` planner turns)
- User runs `blast bb declare "Fix typo"`, `blast bb add t61 "Fix README" --role implementer`, worker finishes (`Wait`), user runs `blast bb resolve t61 --summary "Fixed"`.
- `planner` item is never created; `$0.00` planner spend; Right Timeline shows `1/1 done`.

---

## 5. Explicit Simplifications & Deletions

- **Delete `_human_idle`** in `blast/harness/handlers.py` — replaced by the `auto: false` column of `on_idle` (no silent auto-close).
- **Delete `director_key` minting (`planner@init`, `planner@replan-2`, …)** in `blast/harness/handlers.py` for new tasks — replaced by the single canonical key `role` (`planner` / `chair`) + `WAKE`.
- **Delete director-reply refusal** in `blast/core/blackboard.py:837-839` — messaging `planner` is now a first-class `HUMAN_REPLY`.
- **Delete `is_auto_task` conflation** across `blast/core/items.py`, `blast/harness/scheduler.py`, `blast/cli/__init__.py`, and `blast/static/app/` — replace with `is_runnable_task` (`run == "running"`) and `is_auto_driven` (`run == "running" and auto`).
- **Delete the scrolling `PlannerBox` card** (`blast/static/app/stream.js`, `plannerBoxModel`, and `blocks.add('planner-box', ...)` in `dashboard.html:2008`), including its disabled "Message the planner" placeholder, "No planner · escalates directly to you" branch, and inline role `<select>` — replaced by the docked `#item-dock` Task Composer (§3.6).
- **Delete stale CLI flags** (`--handoff`, `--payload`, `--target`, `--kind manual`, `bb hold|release`) and full-chain pre-filing examples from `.claude/skills/blast/SKILL.md` and `.agents/skills/blast/SKILL.md`.
