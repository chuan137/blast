# Feature: Project & Task Lifecycle (Declare, Configure, Filter, Resolve)

> **Capability ID**: `feature.task.lifecycle`
> **CLI Commands**: `blast project init|ls|show`, `blast bb declare`, `blast bb ls`, `blast set`, `blast bb resolve`
> **Web Routes**: `/?project=<id>` -> `/?project=<id>#<task>`
> **HTTP APIs**: `GET /api/projects`, `GET /api/state?project=<id>`, `GET /api/live?project=<id>`, `POST /api/tasks/resolve`

## 1. What it is
- Registers a project with its own blackboard (`$BLAST_HOME/projects/<id>/blackboard.jsonl`), declares tasks with target/constraints/tags/budget, adjusts task run settings, filters tasks in the sidebar, and closes tasks (`RESOLVED` / `ABANDONED` / `BUDGET_LIMITED`).

---

## 2. CLI Surface

### How to drive it
```bash
# 1. Verify project registration
blast/skills/verify-blast/bin/run-cli project ls

# 2. Declare a task with target, constraint, tags, and cost cap
blast/skills/verify-blast/bin/run-cli bb declare "Optimize calc.add" \
  --target "Zero-overhead addition with unit tests" \
  --constraint "Pure Python only" \
  --tag perf,core \
  --max-cost 3 --json

# 3. Inspect list and adjust task settings
blast/skills/verify-blast/bin/run-cli bb ls --tag perf --json
blast/skills/verify-blast/bin/run-cli set t1 --tag urgent --max-cost 5 --json

# 4. Close the task
blast/skills/verify-blast/bin/run-cli bb resolve t1 \
  --status RESOLVED \
  --summary "Verified calc.add performance and tests" --json
```

### Observable Verification (CLI)
- **Exit Code**: `0` for valid transitions; `3` if attempting to write/reply to an already-resolved task.
- **Stdout Contract (`--json`)**:
  - `bb declare --json` returns task id (`t1`), `TASK_CREATED` record, and tags.
  - `bb ls --tag perf` includes `t1` while open; omitted from default `bb ls` after `resolve`, shown under `bb ls --all`.
  - `set t1 --json` reflects updated `settings.max_cost_usd` (`5.0`) and tags (`perf`, `core`, `urgent`).
- **Disk Side Effects**:
  - `$BLAST_HOME/projects/demo/blackboard.jsonl` contains `TASK_CREATED` and `TASK_RESOLVED` records.
  - `$BLAST_HOME/projects/demo/tasks/t1/settings.json` persists `max_cost_usd`.

---

## 3. Web UI Surface

### How to reach it
1. Start the sandbox server (`bin/sandbox start`) and open `http://127.0.0.1:18765/?project=demo`.
2. Wait for `#server-status-pill` (live SSE indicator) to appear and `#nav-view-tasks` to populate.

### How to drive it
1. **Sidebar filtering**:
   - Filter by status via `#task-status-filter` (`ALL` / `ACTIVE` / `RESOLVED`).
   - Filter by tag via `#task-tag-filter` (appears when tasks carry tags) or search text via `#search-input`.
2. **Select task**: Click the task row in `#nav-view-tasks` (`[role="button"]`) or navigate directly to `#t1`.
3. **Close task via UI**:
   - Click `#view-menu-btn` -> click menu item `Close task…`.
   - In `#modal-resolve-task`, select status (`#btn-status-resolved`, `#btn-status-abandoned`, or `#btn-status-budget-limited`), enter summary in `#modal-resolve-conclusion`, and submit.

### Observable Verification (Web UI)
- **Header & Brief**: `#task-title-text` shows `"Optimize calc.add"`; `#task-status-pill` (`#task-status-text`) reflects open vs. resolved state; `#task-tags` renders `#perf`, `#core`, `#urgent`; `#task-brief` shows target and constraints.
- **Network**: `POST /api/tasks/resolve` returns `200 OK`; toast displays `✓ Task marked as RESOLVED`.
- **Console**: Zero uncaught exceptions; no failed `/api/*` requests.
- **Screenshot Evidence**: Capture sidebar + center header (`#center-bar`) showing status transition and tag chips.

---

## 4. Cross-Surface Consistency

- **Pattern A (CLI -> Web SSE Live Refresh)**:
  1. Keep `/?project=demo` open in the browser.
  2. Run `bin/run-cli bb declare "Second task" --tag ui` and `bin/run-cli set t2 --tag urgent` in the terminal.
  3. **Verify**: Without manually reloading the page, SSE `/api/live` refreshes `#nav-view-tasks` to show `t2` and `#task-tag-filter` updates with `ui` and `urgent`.
- **Pattern B (Web -> CLI Parity)**:
  1. Close `t2` via `#modal-resolve-task` in the browser with status `ABANDONED` and summary `"No longer needed"`.
  2. Run `bin/run-cli bb ls --all --json` and `bin/run-cli bb show t2`.
  3. **Verify**: CLI reports `t2` closed with `ABANDONED` and matching summary authored by `human`.

---

## 5. Gotchas & Known Quirks
- `bb declare --auto` sets the task's director to `planner` and run state to `running`; only safe to verify without spend when the server was launched with `--no-agents` (the default in `bin/sandbox start`).
- `#project-pick` (`#project-select`) stays hidden until a second project is registered in the sandbox home (`bin/run-cli project init second --root ...`).
- Selecting a task updates `window.location.hash` to `#<task>` via `history.replaceState`/`pushState`; `#task-status-filter` defaults to `ALL`.
