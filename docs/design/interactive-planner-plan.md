# Interactive Planner & Task Drive Mode — Implementation Plan

Design spec: [interactive-planner.md](interactive-planner.md).

> **状态说明（t111）**：本计划已实现；其中 planner 用 `yield` 驱动自适应循环的部分已被 t101 收窄（planner 的 yield 只剩 `ask`），见 [interactive-planner.md](interactive-planner.md) 开头说明与 [form-role-fields.md](form-role-fields.md)。
Each phase is independently testable and leaves `pytest` green.

---

## Phase 1: Settings Split (`run` vs `auto`) & `on_idle` Unification

**Goal:** Separate worker execution (`run`) from autonomous planning (`auto`), remove silent auto-close in `_human_idle`, and support `WAKE` on the single canonical director item.

| File | Changes |
|---|---|
| `blast/core/settings.py` | Add `auto` (`bool`, default `False`) to `SETTINGS_FIELDS`, `clean_settings`, `check_changes`, `merge_settings`, `apply_settings`, and `describe`. Default `director` remains `"planner"` (unset defaults to `"planner"` in `on_idle`). |
| `blast/core/common.py` | Add `"WAKE"` to `MESSAGE_ACTIONS` with required fields (`item`, `why`, `summary`, optional `final`). |
| `blast/core/items.py` | Add `is_runnable_task(t)` (`run == "running"`) and `is_auto_driven(t)` (`run == "running" and bool(t.get("auto"))`); remove `is_auto_task`. Update `fold` / `item_state` transition table so `WAKE` transitions a `done` director item to `open` (`ready`), recording `why` and `final`, and clearing `reply`. Reset `yields` on a director item when a new `HUMAN_REPLY` or `WAKE` starts a new turn (so `max_yields` bounds one turn's delegation loop, not the lifetime of a persistent planner). Track `consecutive_auto_wakes(entries, key)` (resets on any `HUMAN_REPLY`). |
| `blast/core/blackboard.py` | In `declare_task`: default `run` to `RUN_DRAFT` (`RUN_RUNNING` when `--running` or `auto=True`), `auto=bool(auto)`. Remove director-reply refusal at `reply_item` (`:837-839`). Add `message_planner(task, summary, *, author, fresh, refs)` which transitions `draft → running`, atomically creates `ITEM(key=role, role=role, title=role.title())` if missing, and appends `HUMAN_REPLY(item=role, ...)`. Add `wake_director(task, role, why, *, final, summary)` for harness `Wake`. Relax `_check_director_report` (`:1453`) to allow text-only `REPORT` (no `items`/`retry`/`close`) when answering a `reply` turn (still required on `WAKE` turns). Refuse `--close RESOLVED` on a bare `WAKE` turn with an `ItemRejected` hint (set terminal `next: "done"` so `routes_done` parks at `Wait`); allow it when answering a person's `HUMAN_REPLY` or after a `human` ask card the planner yielded since its last `WAKE` settled; `BUDGET_LIMITED` stays allowed on a `final` wake. |
| `blast/harness/handlers.py` | Add `Wake(role, why, final, summary)` to `Result`. Delete `_human_idle` and `director_key` minting. Implement the unified `on_idle` table (§3.3): never silently `Close(RESOLVED)` on `routes_done` (return `Wait` in both `auto: false` and `auto: true`); when `not is_auto_driven(task)` return `Wait(...)` for all non-flow idle cases; when `is_auto_driven(task)` return `Wake(...)` on `start`, non-done `drained`, `stuck`, and `over_budget` (respecting `consecutive_auto_wakes < max_directors`). |
| `blast/harness/scheduler.py` | Replace `is_auto_task` checks with `is_runnable_task` for item dispatch and comment turns. In `_apply`, handle `Wake` via `eng.wake_director(...)`. |

**Verification:**
```bash
uv run pytest tests/test_settings.py tests/test_items.py tests/test_handlers.py tests/test_scheduler.py tests/test_blackboard.py
```
Add tests covering:
- `declare_task()` defaults to `run="draft", auto=False` (`run="running"` when started); adding one explorer on a started task runs it and `on_idle` returns `Wait` (no auto-close, no auto-replan).
- `message_planner` lazily creates `planner`, writes `HUMAN_REPLY`, makes `planner` ready; text-only `REPORT` succeeds on reply turn and fails on `WAKE` turn.
- `auto=True` writes `WAKE` on `start`/`drained`/`stuck`, resumes the same `planner` item, and resets consecutive wake count after a human message.
- `--close RESOLVED` is refused on a bare `WAKE` turn, and accepted on a reply turn and after a yielded `human` ask card settled; a `final` wake still closes `BUDGET_LIMITED`.

---

## Phase 2: Prompting, Runner & Incremental Planning Policy

**Goal:** Wire `director_prompt` for interactive human messages vs. autonomous wakes, and switch planner + `/blast` skill to one-step-at-a-time planning, with one-phase-at-a-time planning and human-confirmed closing as built-in defaults (no task prompt needed).

| File | Changes |
|---|---|
| `blast/agents/prompting.py` | In `director_prompt(ctx)`: when `work["reply"]` is pending and `ctx.resume` is true, send compact `reply_lines(reply, True)` + delta of items that changed since the last planner turn (so resumed planner sees newly completed worker reports!). When fresh, include task details + items + `reply_lines(reply, False)`. Tell the planner explicitly when it is answering a person's message (discussion-only `REPORT` allowed) vs. an autonomous `WAKE`. |
| `blast/agents/runner.py` | Ensure `planner` reply turns resume `last_session` (subject to `PLANNER_RESUME_WITHIN` and `not fresh`) and carry `work.reply` on `AGENT_STARTED`, matching worker reply turns. |
| `blast/prompts/planner/ROLE.md` | Replace "Linear pipeline with auto-close" default with **Incremental planning**: add only the immediate unblocked step(s) whose inputs are known; omit `next` on exploratory/design steps; teach the Planner how to drive multi-step requests without closing (`report --items` with `next`+`staged` for fixed chains, or `blast bb yield --items` for adaptive loops like `impl → review → fix`, ending with a summary `REPORT` and no `--close`); never `--close` unless the person asked to close (or `final` budget wrap-up); document discussion-only `REPORT` when replying to a person's message. Bake two defaults in: **one phase at a time** (for a multi-phase goal, file and drive only the current phase, report back, and plan the next only after it passes; never pre-file all phases) and **park at `ChangesCard` instead of auto-closing** (terminal `reviewer` uses `next: {"pass": "done", "fail": null}`, never asking `"done? merge? commit?"` and never calling `--close RESOLVED` on a woken turn). |
| `.claude/skills/blast/SKILL.md` & `blast/skills/blast/SKILL.md` | Rewrite "Putting work on the board" to teach one-step-at-a-time filing (`bb declare` → add 1 explorer → inspect → `bb msg` or add next step). Delete stale flags (`--handoff`, `--payload`, `--target`, `--kind manual`, `bb hold|release`) and document `--goal`, `--constraint`, `--ref`, `--attach`, `blast bb msg`, and `blast set --auto on\|off`. |

**Verification:**
```bash
uv run pytest tests/test_prompting.py tests/test_roles.py tests/test_runner.py
```
Add tests covering:
- Resumed planner reply turn includes both the user's message (with `@item` expansion) and newly completed item summaries since the previous planner turn.
- Fresh planner reply turn includes full task state + user message and states that a discussion-only `REPORT` is valid.
- The planner prompt (`ROLE.md` as rendered) states the one-phase-at-a-time default and parks terminal reviews via `next: {"pass": "done", "fail": null}` rather than `--close RESOLVED`.

---

## Phase 3: CLI & HTTP API

**Goal:** Expose interactive planner messaging and `auto` toggling cleanly across CLI and HTTP API.

| File | Changes |
|---|---|
| `blast/cli/__init__.py` | Add `blast bb msg <task> <text> [--fresh] [--ref ...]` (calls `message_planner`). Update `blast bb declare` to default to `run="draft"` (`--running` starts with `auto=False`; `--auto` starts with `auto=True`). Update `blast set <task>` to accept `--auto on\|off`. Update `bb show <task>` to render `planner` turns inline chronologically and print interactive `next:` hints (`blast bb msg`, `blast set --auto on`, `blast bb resolve`). Update `bb ls` to surface drained interactive tasks under a `waiting on you` hint. |
| `blast/server.py` | Add `POST /api/tasks/message` (`{"project", "task", "text", "fresh"?, "refs"?}`) calling `message_planner` + `scheduler.poke()`. Extend `POST /api/tasks/config` to accept `"auto": bool` (in addition to `"state"` and `"director"`). |
| `blast/dashboard.py` | Include `auto` boolean and `drained_waiting` flag in task projections returned by `/api/state`. Ensure `work_item_counts` excludes the director item so progress reads `N/M done` over worker items only. |

**Verification:**
```bash
uv run pytest tests/test_cli.py tests/test_server.py tests/test_dashboard.py
```

---

## Phase 4: Dashboard UI (Live Task Composer & Chronological Planner Stream)

**Goal:** Turn the Main Timeline into a live chat with the task's Planner interleaved with worker cards, and replace the disabled Director box with the active Task Composer + `Auto` toggle.

| File | Changes |
|---|---|
| `blast/static/app/lib/board.js` & `blast/static/app/lib/models.js` | Split `planner` item's records into chronological conversation blocks in the main stream (`planner-msg` for `HUMAN_REPLY` / `WAKE`, `planner-reply` for `REPORT` + linked spawned items) instead of folding all planner turns into one `StoryBlock` at index 0. Keep worker items as `StoryBlock` cards. |
| `blast/static/app/lib/thread.js` | Exclude the `planner` item from worker `done/total` in `rightTimelineModel`, while keeping its spend in task total cost. |
| `blast/static/app/stream.js` | Delete `PlannerBox` and its `'planner'` entry from `KINDS` (the Main Timeline no longer renders a floating card at the end of the scroll stream). |
| `blast/static/app/composer.js`, `blast/static/app/stream.js` & `blast/static/dashboard.html` | Reuse `#item-dock` on the Main Timeline (when `!currentItemKey && currentViewMode === 'THREAD'`) to mount the docked Task Composer (§3.6): `Composer` ("Message planner…", `@item`/`#`/`[[ref]]` completion, `Send` / `Start fresh`) wired to `POST /api/tasks/message`, with one-line footer drive controls (`▶ Start` / `▶ Auto` on `draft`, `▶ Auto` / `⏸ Pause auto` + `Pause` when active, `▶ Resume` / `▶ Auto` when paused, `Resume` when closed), plus collapsible `ChangesCard` (`Review` / `Commit` / `Merge` / `Close`) rendered at the end of the stream when `drained_waiting`. Remove `blocks.add('planner-box', ...)` from `dashboard.html:2008`. |
| `docs/design/work-item-forms.md`, `board-messages-events.md`, `item-threads.md` | Fold the landed `run`/`auto` settings, `WAKE` message, unified `on_idle` table, and live Task Composer in place (removing the disabled placeholder note and resolved open questions, with no chronological errata). |

**Verification:**
```bash
uv run pytest tests/test_dashboard_js.py
```
Plus end-to-end verification in an isolated sandbox using the `verify-blast` skill (CLI `bb show` + Dashboard Main Timeline + Right Timeline paired snapshot check across `N=0` empty task, drained interactive task, pure-discussion planner turn, and `auto=true` toggle).

## t94: Observation cursor in `on_idle`

| File | Change |
|---|---|
| `blast/harness/handlers.py` | `on_idle` wakes a `drained` / `stuck` task only if `has_unobserved_input`: a worker `REPORT` / `BLOCKED` newer than the director's last `ok` non-comment run start (`_observed_cursor`). A failed / timed-out / unfinished run does not advance the cursor; no prior run wakes as before. Branch `on_route_stop` / `unrouted_stops` still use `_last_director_start` (any outcome); the two cursors are not unified. A summary-only `REPORT` on a stuck wake ends the turn and still drops un-retried blocked items (existing implicit drop); it is not a hold. `start`, `over_budget`, `routes_done`, director-blocked and flow rows are unchanged; `HUMAN_REPLY` / `yield_return` keep their ready/resume path. |
| `tests/test_handlers.py` | Scenario 6 replay (own drop → repeated scans `Wait`), new worker evidence wakes, failed run keeps input pending, mid-run report stays pending, over-budget still wakes. |
