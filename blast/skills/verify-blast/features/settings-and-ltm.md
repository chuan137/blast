# Feature: Server/Task Settings & Long-Term Memory (LTM)

> **Capability ID**: `feature.settings.ltm`
> **CLI Commands**: `blast set`, `blast bb resolve --learning`, `blast mem query|stale|retire|replace`, `blast bb show --ltm`
> **Web Routes**: `/?project=<id>#<task>?view=settings` (Server Settings) & `/?project=<id>#<task>?view=audit` (Task Settings)
> **HTTP APIs**: `GET /api/settings`, `POST /api/settings`, `POST /api/tasks/config`, `GET /api/memories`, `POST /api/memories/{retire,replace}`, `GET /api/memories/staging[/item]`, `POST /api/memories/staging/{promote,drop}`, `GET /health`, `POST /embed`

## 1. What it is
- Manages two configuration layers and shared Long-Term Memory:
  1. **Server-wide Settings (`$BLAST_HOME/settings.json`)**: Default agent models, timeouts, concurrency caps (`GET/POST /api/settings`, `settings-page.js`).
  2. **Per-task Settings (`tasks/<task>/settings.json`)**: Run state (`idle` / `running` / `paused`), director (`planner` / `none`), cost cap, max attempts, per-role models (`blast set`, `POST /api/tasks/config`, `task-settings.js`).
  3. **Long-Term Memory (`events.jsonl` + `events.vecs.f32`)**: Distilling learnings on task resolution (`--learning`) and retrieving them via hybrid semantic search (`blast mem query`).

---

## 2. CLI Surface

### How to drive it
```bash
# 1. Per-task settings via CLI
blast/skills/verify-blast/bin/run-cli bb declare "Tune worker pool" --target "Safe limits"
blast/skills/verify-blast/bin/run-cli set t1 --max-cost 4.5 --max-attempts 2 \
  --model explorer=haiku --tag ops --json
blast/skills/verify-blast/bin/run-cli set t1 --json

# 2. Resolve with reusable LTM learnings (requires local/cached embedding model or --embed server)
blast/skills/verify-blast/bin/run-cli bb resolve t1 \
  --summary "Documented safe concurrency limits" \
  --learning "Sandbox worker pool must cap at 4 threads to avoid SQLite lock contention" \
  --category constraint --tag concurrency --json

# 3. Query LTM (uses local cached model or BLAST_EMBED_URL)
blast/skills/verify-blast/bin/run-cli mem query "worker pool lock contention"
```

### Observable Verification (CLI)
- **Exit Code**: `0` for `set`, `bb resolve --learning`, and `mem query`.
- **Settings Persistence**: `set t1 --json` returns updated `settings.max_cost_usd: 4.5`, `max_attempts: 2`, `models: {"explorer": "haiku"}`, and persists to `$BLAST_HOME/projects/demo/tasks/t1/settings.json`.
- **LTM Persistence & Retrieval**:
  - `$BLAST_HOME/events.jsonl` gains a new record with `repo: "demo"`, `category: "constraint"`, and model metadata.
  - `mem query "worker pool lock contention"` ranks the newly recorded learning at the top.

---

## 3. Web UI Surface

### How to reach it
1. **Server Settings**: Click `#settings-btn` in the top-left bar, or navigate to `http://127.0.0.1:18765/?project=demo#t1?view=settings`.
2. **Task Settings**: Click `#view-menu-btn` -> `#mode-btn-audit` (shortcut `3`), or navigate to `http://127.0.0.1:18765/?project=demo#t1?view=audit`.

### How to drive it
1. **Server Settings (`settings-page.js`)**:
   - Inspect `[data-settings]` rows showing each key's value, source (`default` / `file` / `flag` / `env`), and editability.
   - Modify an editable control (saves immediately via `POST /api/settings` with `{changes: {key: value}}`).
   - Verify CLI-flag-pinned keys (from server launch flags) render disabled/locked rather than silently failing.
   - Close with `.ts-close` or `Esc`.
2. **Task Settings (`task-settings.js`, inside Audit view)**:
   - Update `max_cost`, `max_attempts`, or run-state controls; each change fires `POST /api/tasks/config`.
3. **Project memory list (`memory-panel.js`, the Settings view's `Long-term memory` tab: click `.st-tabs [data-tab=memory]`)**:
   - Seed memories with `bb resolve --learning` (server started with `--embed`); commit a change to a file a memory names to make it "Possibly stale".
   - Filter all / possibly stale; select rows, all shown, or `Select stale`.
   - `Edit` -> change text -> `Save` (replace); `Retire` -> `Confirm retire`; `Retire selected (N)` -> `Confirm retire N`.

4. **Memory candidates (`staging-panel.js`, same `Long-term memory` tab, above the memory list)**:
   - Candidates live in `$BLAST_HOME/projects/<id>/staging/`; seed them with `run-cli mem staging import` or a pipeline run. Never copy in the real staging.
   - Filter by status (`pending` by default; each button shows its count) and by `Task filter`; clicking the pressed filter reloads.
   - `Show details`: excerpt, source, proposed supersedes and audit records.
   - `Promote` -> form prefilled from the latest model decision (else the candidate) -> `Confirm promote`. `Drop` -> `Reason` -> `Confirm drop`. `Cancel` sends nothing.
   - Actions by status: `pending`/`held` both, `dropped` Promote only, `promoted`/`merged` none.

### Observable Verification (Web UI)
- **Network**:
  - `GET /api/settings` returns `200 OK`; `POST /api/settings` returns `200 OK` with updated `source: "file"`.
  - `POST /api/tasks/config` returns `200 OK` and updates `#task-cost-badge` / `#task-status-text`.
  - Candidates panel: one `GET /api/memories/staging` per filter change; `GET .../staging/item` only on `Show details` or `Promote`. A promote or drop posts once, then reloads both lists. `409` (stale status or audit running), `400` and `503` (`--no-embed`, promote only) show the server text and keep the typed values. If a `409` finds the status changed since the form opened, or the current status cannot be read, `Confirm` is disabled until `Cancel` and reopen; a `409` with the same status (audit running) can be retried. Each row shows its task (`source.task`).
  - Memory panel: exactly one `GET /api/memories` per page load (no refetch loop); each action posts once, then reloads the list. Edit returns `503` under `--no-embed` and shows it in `.mem-err`.
- **Error Handling**: Invalid values surface cleanly inside `.ts-err` without breaking the page.
- **Screenshot Evidence**: Capture `[data-settings]` page showing changed vs. default/locked indicators, and the Audit page showing Task Settings.

---

## 4. Cross-Surface Consistency

- **Pattern A (Web Task Settings -> CLI Inspect)**:
  1. Open `#t1?view=audit` and change the task's `max_cost` to `7` in the Task Settings form.
  2. Run `bin/run-cli set t1 --json`.
  3. **Verify**: CLI reports `max_cost: 7` matching the UI immediately.
- **Pattern B (CLI Settings -> Web Audit View)**:
  1. Run `bin/run-cli set t1 --max-attempts 5 --model reviewer=sonnet`.
  2. Open or refresh `#t1?view=audit`.
  3. **Verify**: Audit Task Settings reflects `max_attempts = 5` and reviewer model override `sonnet`.
- **Pattern C (Web memory list -> CLI)**:
  1. Retire a memory in the Settings view's memory list.
  2. Run `bin/run-cli mem query "<its text>" --scope all`.
  3. **Verify**: the retired memory is no longer returned; an edited one returns its new text and id.

---

## 5. Gotchas & Known Quirks
- **Embedding model latency**: `bin/sandbox start` passes `--no-embed` by default (so `/health` returns `503` and `POST /embed` is disabled). For LTM/embedding tests, either start the server with `bin/sandbox start --embed` (waits ~20s in background while `/health` reports `"loading"`) or set `BLAST_EMBED_URL=local` for CLI-only `mem query` tests using the cached HuggingFace model (`all-MiniLM-L6-v2`).
- **Pinned server flags**: Any server option passed on the `blast-server` command line appears as `source: "flag"` and `editable: false` in `GET /api/settings` — that is expected behavior, not a bug.
- **Never run real agents during settings verification**: Changing a task's run state to `running` in `#t1?view=audit` is completely safe when the sandbox server was started with `bin/sandbox start` (`--no-agents`).
