# Single-Axis `run` Lifecycle & Unified Subthread Routing — Plan

Design spec (pure delta against `main`): [branch-routing-and-waterfall.md](branch-routing-and-waterfall.md).

> **状态说明（t111）**：本计划已实现。其中“forbid cross-role worker yield”已由角色的 `yields_to` 白名单落实；review 现由 implementer 的 `review` role 字段自动驱动（t101，[form-role-fields.md](form-role-fields.md)）。
Each phase is lightweight, independently testable, and leaves `uv run pytest` green.

---

## Phase 1: Single-Axis `run` Lifecycle, Open Thread Roots & Branch-Level Wake

**Goal:** Delete the redundant `auto` setting (`run == "running"` + `director != "none"` puts Planner on duty), keep `role: None` thread roots `open` across reactive `next: null` / failed steps (and reopen on follow-ups), wake the Planner on branch stops (`on_route_stop`) without waiting on sibling threads, and project terminal child takeaways onto completed thread roots.

| File | Changes |
|---|---|
| `blast/core/settings.py` & `blast/core/common.py` | 1. Add `"none"` to `DIRECTORS = ("planner", "chair", "none")` so person-directed mode persists in `settings.json` while omitted `director` defaults to `"planner"`.<br>2. **Delete** `"auto"` from `SETTINGS_FIELDS`, `SETTINGS_COPIES`, `check_changes`, `apply_settings`, and `describe` (`clean_settings` ignores legacy `"auto"` on disk). |
| `blast/core/items.py` | 1. Replace `is_auto_driven(t)` with `is_directed_task(t)` (`is_runnable_task(t) and not t.get("flow") and t.get("director") != "none"`); update `drained_waiting` accordingly.<br>2. In `ready_containers` (`:1034`): a `role: None` thread root `C` closes **only when** all non-staged children are `done`/`dropped`, `branch_returns(task, C.key)` is non-empty (`"done"` reached), and no child of `C` is `blocked` or an unrouted stop.<br>3. In `validate_add` (`:1306-1313`): allow `next: "done"` on items whose `parent` is a `role: None` root, and allow adding new items under a `done` `role: None` root (reopening `C` to `open` in `_set_item`). |
| `blast/core/blackboard.py` | 1. In `declare_task` (`:475`): remove `auto` persistence; accept optional `director` (`"none"` for `bb add --new`); map `run="running"` (or legacy `auto=True` arg) to `RUN_RUNNING`, else `RUN_DRAFT`.<br>2. In `message_planner` (`:898`): transitioning `draft → running` also clears `director == "none"`.<br>3. **Delete** `_start_wake_role` and `start_wake` (`:1219-1244`).<br>4. In `_check_director_report`: permit a summary-only hold `REPORT` on a `WAKE` turn while sibling worker items remain active.<br>5. In `reply_task` (`:846`): when a person replies on a `role: None` thread root, wake `planner` scoped to that root so the answer and new `parent: "<root>"` steps stay inside that Subthread. |
| `blast/harness/handlers.py` & `blast/harness/scheduler.py` | 1. Replace `is_auto_driven` with `is_directed_task`. Add `unrouted_stops(task)` and `on_route_stop(task)` (spec §3.3B) over items whose `parent` is `None` or an `open` `role: None` root.<br>2. In `scheduler._tend` (`:661-668`): when `not idle(state, running)` and `is_directed_task(state)` and `role not in running`, run `on_route_stop(state)` and `apply` any `Wake`.<br>3. In `scheduler._close_containers` (`:699-702`): record the terminal child's takeaway `summary` from `branch_returns` instead of `"N branch(es) returned."`. |
| `blast/cli/__init__.py`, `blast/server.py`, `blast/dashboard.py` | 1. Keep `--auto` on `bb declare` and `bb add --new` as CLI alias for `--running`; remove `blast set --auto` and `/api/tasks/config` `auto`. In `_add_new`, pass `director="none"` and default `next="done"`.<br>2. Fix `_task_hint` (`:433-460`) and `_items_block` (`:1213-1217`) to check `is_directed_task(t)` and update `_handler_word` to `"wakes the planner"`.<br>3. In `dashboard.py` (`items_view`): roll up descendant `git` diff stats and terminal `verdict` onto `role: None` thread roots. |

**Verification:**
```bash
uv run pytest tests/test_settings.py tests/test_items.py tests/test_blackboard.py tests/test_handlers.py tests/test_scheduler.py tests/test_cli.py tests/test_server.py tests/test_dashboard.py
```

---

## Phase 2: Unified Thread Projection (No Separate Subtask/Waterfall UI) & Signal-Only Planner

**Goal:** Render `role: None` thread roots through the exact same `StoryBlock` ↔ `ItemView` Subthread model (1:1 `<n> replies` count, zero synthetic duplicate `ItemOutput`, zero new `'subtask'` or `'waterfall'` chrome), surface only high-signal Planner turns, simplify the dock to `Start`/`Pause`/`Resume`, and indent `parent` threads in `bb show`.

| File | Changes |
|---|---|
| `blast/static/app/lib/board.js` | 1. For `role: null` thread roots in `storyItems` (`:367-425`): derive `firstStart` / `ts` from the earliest started descendant run (so an active thread sits in `past` rather than `Planned`) and derive `storyState` as `'running'` while any descendant is `running`/`ready`.<br>2. On `planner-reply` (`:445`): set `logic: lastTrigger !== 'HUMAN_REPLY' && !e.close && (mine.length > 0 \|\| hadRetryOrDrop)` so mechanical `WAKE` dispatches stay `.is-logic` while human replies, `--close`, and standalone synthesis/hold `REPORT`s render visibly. |
| `blast/static/app/lib/thread.js` & `blast/static/app/lib/models.js` | 1. In `itemThread` (`thread.js:293`): set `outputIsReply = Boolean(item && item.role) && discussionBlocks.some(isMessageBlock) && hasOwnOutput`. Single-pass atomic items (`0` children, `0` replies) keep `messageCount = 0` and render inline via `ItemFullCard`'s existing `includeOutput={true}` (no fake `1 reply` micro-subthread on Main Timeline or on child step cards inside a Subtask), automatically promoting to an inline chronological thread as soon as a human replies or a child is yielded; `role: null` Subtask roots always keep `outputIsReply = false` (no duplicate synthetic output row).<br>2. In `renderStoryBlock` (`models.js:100-224`) & `ItemFullCard` (`item-view.js:357`): attribute `role === null` Subtask roots to their creator (`planner`), displaying the latest settled child takeaway + rolled-up `diff` + `<n> replies` preview.<br>3. In `taskDockModel` (`thread.js:786-814`): collapse to single-axis `run` controls (`▶ Start`, `⏸ Pause`, `▶ Resume`, `Resume`). In `planNext` (`models.js:52`): check `task.director !== 'none'`. Extend `rowVerdict` in `thread.js` to cover `recommendation`. |
| `blast/cli/__init__.py` | In `_items_block` (`:1253-1265`): order items topologically and indent `parent` children (`  ↳ `) directly under their parent thread root. |

**Verification:**
```bash
uv run pytest tests/test_cli.py tests/test_dashboard.py tests/integration/test_dashboard_js.py tests/integration/test_dashboard_dom.py
```

---

## Phase 3: Planner & Worker Thread Rules + Reference Doc Sync on Landing

**Goal:** Teach the Planner multi-thread decomposition (`role: null` thread roots for $\ge 2$ multi-step directions, per-thread reviews, reactive `next: null`), forbid cross-role worker `yield`, and sync canonical reference docs once tests pass.

| File | Changes |
|---|---|
| `blast/prompts/planner/ROLE.md` | 1. **Multi-direction threads:** Keep single-goal tasks flat (`parent: null`); for $\ge 2$ independent multi-step directions, create one `role: null, next: "done"` thread root per direction and file its steps with `parent: "<thread_key>"`, each with its own scoped `reviewer` (`next: {"pass": "done", "fail": null}`).<br>2. **Reactive `next: null`:** Omit `next` on `explorer` steps (never `yield` threads); when woken by `on_route_stop`, append the concrete follow-up steps into the same `parent` thread. |
| `blast/prompts/WORKER.md` | Clarify `yield`: use `blast bb ask` for human input needed to complete your own form; **never** cross-role `yield` `implementer` items from `explorer` or `reviewer`. |
| `blast/skills/blast/SKILL.md` & `.claude/skills/blast/SKILL.md` | Update `/blast` instructions for single-axis `run` (`declare --running` / `bb msg` for multi-step tasks; `bb add --new ... --running` for standalone 1-item chores). |
| `docs/design/interactive-planner.md`, `work-item-forms.md`, `board-messages-events.md` | Once Phases 1–3 land and pass tests, fold the removal of `auto`, open thread-root completion/reopen rules, and `on_route_stop` into the reference specs. |

**Verification:**
```bash
uv run pytest
```
