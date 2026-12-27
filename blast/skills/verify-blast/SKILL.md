---
name: verify-blast
description: >-
  Dual-surface (CLI + Web UI) Feature Map and isolated sandbox runner for verifying blast features end-to-end.
  Use when verifying changes to blast CLI, Blackboard state machine, HTTP API, or Web Dashboard UI, checking cross-view consistency (CLI bb show vs Main Timeline vs Subthread vs Changes Diff), or capturing visual evidence without touching ~/.blast or invoking live LLM agents.
---

# `verify-blast` — Dual-Surface Feature Map & Verification Skill

`blast` has two tightly coupled surfaces backed by the same append-only JSONL blackboard (`$BLAST_HOME/projects/<id>/blackboard.jsonl`):

- **CLI Surface (`bin/run-cli`)**: Fast lane for state construction, rule/exit-code assertions, and text inspection (`blast bb show`). Millisecond latency, zero DOM overhead.
- **Web UI Surface (`http://127.0.0.1:18765`)**: End-to-end visual & interaction workbench (`dashboard.html` + Preact modules in `blast/static/app/`), live-refreshed via SSE (`/api/live`).

Every feature in `features/` defines **both surfaces under one contract**, plus **Cross-Surface Consistency** checks that enforce the repo's [design skill](../design/SKILL.md) invariants (*1 Entity = 1 Mental Model*, *N = 0 clean*, *Paired Snapshot Comparison*).

---

## 1. Quick Start: Isolated Verification Sandbox

Never test against `~/.blast` or the production `:8765` launchd service. Always use `bin/sandbox` (defaults to `/tmp/blast-verify` on port `18765`):

```bash
# 1. Create a fresh sandbox home + git repo (with calc.py & test_calc.py) + project "demo"
blast/skills/verify-blast/bin/sandbox reset

# 2. Start isolated dashboard server (--no-embed --no-agents --no-next-guess: starts in <1s, $0 LLM cost)
blast/skills/verify-blast/bin/sandbox start

# 3. Drive state via CLI fast lane
blast/skills/verify-blast/bin/run-cli bb declare "Speed up calc" --target "Make add() fast"
blast/skills/verify-blast/bin/run-cli bb ls --items

# 4. Get the exact Web UI URL for browser inspection
blast/skills/verify-blast/bin/sandbox url t1

# 5. Teardown when done
blast/skills/verify-blast/bin/sandbox stop
```

> Override defaults with `BLAST_VERIFY_DIR`, `BLAST_VERIFY_PORT`, or `BLAST_VERIFY_PROJECT` when running parallel sandboxes. Pass `--embed` to `bin/sandbox start` only when testing LTM semantic search (`features/settings-and-ltm.md`).

---

## 2. Feature Map Index (Capability -> CLI -> Web UI -> API)

| Feature Spec | Capability ID | CLI Commands | Web Route / Hash | Key HTTP APIs |
|---|---|---|---|---|
| [task-lifecycle.md](features/task-lifecycle.md) | `feature.task.lifecycle` | `project init/ls`, `bb declare`, `bb ls`, `set`, `bb resolve` | `/?project=<id>#<task>` | `GET /api/projects`, `GET /api/state`, `GET /api/live`, `POST /api/tasks/resolve` |
| [work-item-flow.md](features/work-item-flow.md) | `feature.item.flow` | `bb add`, `bb yield`, `bb report` (`--form-json`/`--field`/`--attach`), `bb show` | `#<task>` (Story) <-> `#<task>/<item>` (Subthread) | `GET /api/state`, `GET /api/ref`, `POST /api/items/report` |
| [human-gates-and-threads.md](features/human-gates-and-threads.md) | `feature.item.human_gates` | `bb ask`, `bb reply`, `bb approve`, `bb settle`, `bb reject`, `bb retry`, `bb drop` | `#<task>` (Action bar / Question card) & `#<task>/<item>` (Composer) | `POST /api/items/{reply,approve,resolve,reject,retry,drop}` |
| [step-outputs-and-diff.md](features/step-outputs-and-diff.md) | `feature.diff.outputs` | `bb declare --worktree`, `bb merged`, `bb show --item` | `#<task>?tab=changes`, `#<task>?tab=changes&diff=<item>&file=<path>` | `GET /api/git`, `GET /api/diff` |
| [settings-and-ltm.md](features/settings-and-ltm.md) | `feature.settings.ltm` | `set`, `bb resolve --learning`, `mem query`, `bb show --ltm` | `#<task>?view=settings`, `#<task>?view=audit` | `GET/POST /api/settings`, `POST /api/tasks/config`, `GET /api/memories`, `POST /api/memories/{retire,replace}`, `GET /api/memories/staging[/item]`, `POST /api/memories/staging/{promote,drop}`, `GET /health`, `POST /embed` |

### Web UI Route Grammar (`blast/static/app/lib/thread.js`)
- **Project**: `?project=<id>` (query string)
- **Task Main View (Deliberation / Story)**: `#<task>`
- **Alternate Center Views**: `#<task>?view=timeline`, `#<task>?view=audit`, `#<task>?view=settings`
- **Item Subthread View**: `#<task>/<item>`
- **Right Panel Tabs**: append `&tab=timeline` (default), `&tab=files`, or `&tab=changes` (plus `&diff=<item>&file=<path>` when inspecting a specific step/file).

---

## 3. Agent Verification Strategy (Token & Speed Triage)

Choose the cheapest surface that provides **deterministic evidence** for the change under test:

1. **Tier 1 — Pure Logic, State Machine, Exit Codes (CLI + pytest only)**
   - Use `bin/run-cli` (and `uv run pytest`) for state transitions, rule refusals (exit code `3`), form validation, and `bb show` text formatting.
   - Skip launching a browser when no HTML/CSS/JS or HTTP payload changed.
2. **Tier 2 — UI Layout, Visual Regression, Interactions (Hybrid Outer-Loop)**
   - **Setup & Teardown via CLI**: Build the exact target state (multi-item graph, blocked item, question card, git worktree diff) in <1s with `bin/run-cli`. Never click through UI setup flows repeatedly.
   - **Inspect & Drive via Browser**: Open the exact deep-link URL (`bin/sandbox url <task> <item>`), execute the target interaction, assert zero console/network errors, and capture screenshot evidence.
3. **Tier 3 — Cross-Surface Parity (CLI <-> Web UI)**
   - **CLI -> Web**: Mutate via `bin/run-cli` while dashboard is open; verify SSE `/api/live` updates the DOM without a manual reload.
   - **Web -> CLI**: Trigger an action in the UI (Approve, Reply, Close task, Task settings); run `bin/run-cli bb show <task>` or `bin/run-cli set <task> --json` to confirm underlying blackboard/settings parity.

---

## 4. Global Gotchas

- **`/health` returns `503` under `--no-embed`**: This is expected (no embedding model loaded). Readiness for dashboard-only verification is `GET /api/projects` returning `200`.
- **Always pass `--no-agents --no-next-guess`**: Without `--no-agents`, setting a task `--run running` spawns real `claude -p` agents. Without `--no-next-guess`, free-text human replies in the Web UI invoke `claude:haiku` to guess the `next` step. `bin/sandbox start` sets both flags automatically.
- **Static assets reload without restart**: Edits to `blast/static/dashboard.html` or `blast/static/app/*.js` are served fresh on page reload; Python changes under `blast/` require `bin/sandbox stop && bin/sandbox start`.
- **Exit Code `3` = Board Rule Refusal**: Intentional business-rule rejection (e.g., invalid state transition, closed task write, dropped item reply), distinct from CLI usage error (`2`) or crash (`1`).
- **Two-step Confirm in Composer**: Destructive or finalizing composer actions (`confirm: true`, e.g., reject/drop) arm an inline confirmation bar (`.cmp-btn[data-act="confirm"]` / `.cmp-btn[data-act="cancel"]`) on the first click and execute on the second.
