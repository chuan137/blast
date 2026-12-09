# Interactive Planner & Task Drive Mode — Implementation Plan

**[DONE]**

代码依据：[blast/harness/handlers.py](../../blast/harness/handlers.py) · [blast/agents/prompting.py](../../blast/agents/prompting.py)。

Design spec: [interactive-planner.md](interactive-planner.md).

> **状态说明（t111）**：本计划已实现；其中 planner 用 `yield` 驱动自适应循环的部分已被 t101 收窄（planner 的 yield 只剩 `ask`），见 [interactive-planner.md](interactive-planner.md) 开头说明与 [form-role-fields.md](form-role-fields.md)。
Each phase is independently testable and leaves `pytest` green.

---

## Phase 1: Task settings and idle handling

**[DONE]**

The initial two-setting design was superseded. A running non-flow task with a director is directed. `director: none` runs ready items and then waits. A person's message and an automatic wake address the persistent director item. See [task settings](board-messages-events.md#task-state-and-settings).

## Phase 2: Prompting, Runner & Incremental Planning Policy

**[DONE]**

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

**[DONE]**

Use `blast bb msg TASK TEXT` or `POST /api/tasks/message` for task-level input. `blast set TASK --run running|paused|draft` controls admission and `--director` selects who directs it. See [Interactive planner](interactive-planner.md).

## Phase 4: Dashboard UI (Live Task Composer & Chronological Planner Stream)

**[DONE]**

The dock posts task messages and shows the control for the current run state. See [the task composer](interactive-planner.md#task-composer).

## t94: Observation cursor in `on_idle`

**[DONE]**

| File | Change |
|---|---|
| `blast/harness/handlers.py` | `on_idle` wakes a `drained` / `stuck` task only if `has_unobserved_input`: a worker `REPORT` / `BLOCKED` newer than the director's last `ok` non-comment run start (`_observed_cursor`). A failed / timed-out / unfinished run does not advance the cursor; no prior run wakes as before. Branch `on_route_stop` / `unrouted_stops` still use `_last_director_start` (any outcome); the two cursors are not unified. A summary-only `REPORT` on a stuck wake ends the turn and still drops un-retried blocked items (existing implicit drop); it is not a hold. `start`, `over_budget`, `routes_done`, director-blocked and flow rows are unchanged; `HUMAN_REPLY` / `yield_return` keep their ready/resume path. |
| `tests/test_handlers.py` | Scenario 6 replay (own drop → repeated scans `Wait`), new worker evidence wakes, failed run keeps input pending, mid-run report stays pending, over-budget still wakes. |
