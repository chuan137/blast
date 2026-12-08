# Side Task (`sidetask`) Design & Roadmap

**[TODO]**

代码依据：[blast/server.py](../../blast/server.py) · [blast/dashboard.py](../../blast/dashboard.py)。

The proposed t140 registry is a dependency. This checkout has separate commit-draft, task-message and item-reply handlers in `blast/server.py`. The registry, Q&A storage, unified endpoint and side view described below are planned.

## v1 Scope (Streamlined Side Thread)

**[TODO]**

Goal: Add non-blocking, zero-side-effect Side Q&A (`sidetask ask`) entered like a subthread, with Promote back to the main workflow.

### Backend

**[TODO]**

- **Registry (proposed `blast/core/sidetask.py`)**: Introduce the registry and register `ask` (`inline`, `parallel`, `ephemeral`) alongside the operations currently served by separate handlers.
- **Isolated storage (`tasks/<T>/sidetasks.jsonl`)**: Separate from `board.jsonl` — supports read, append Q&A turn, and clear. Never touches `board.jsonl`, `fold_blackboard`, scheduler state, or `writer_gate`.
- **Unified inline endpoint (`GET/POST /api/tasks/sidetask`)**:
  - Three explicit targets: `task` (goal + item summaries), `item` (+ item brief/report), `diff` (+ file diff hunk).
  - Shared context helper (~30 LOC) reused by both `commit_draft_action` and `sidetask ask`.
  - Model tiers: `Fast` = `haiku` (default, 2–5s); `Deep` = project's `explorer` model. Multi-turn context via request history.

### Frontend

**[TODO]**

- **Entry points**: `?` button on item hover toolbar (`blocks.js`), diff file header (`changes.js`), and task top bar (`? Side`).
- **Subthread UX**: Opens in `#view-item` style (`← Back` + pinned Target card + existing `Message` rows + `#item-dock`) while `#right-inspector` (`Timeline | Files | Changes`) stays usable side-by-side.
- **Dock & Promote**: `Fast / Deep` toggle + 2–3 target-aware quick chips (`Explain changes`, `Why this approach?`, etc.). Each answer offers `→ Send to Planner` (`/api/tasks/message`), `→ Reply @<item>` (`/api/items/reply`), and `Retry with Deep`.
- **Clean main timeline**: Main stream only shows a compact link (`Side · N messages ›`) when a side thread exists.

### v1 Simplicity Constraints

**[TODO]**

- Zero changes to `scheduler.py`, `blackboard.py`, `items.py`, or `board.jsonl` schema.
- Frontend logic isolated in one small module (`blast/static/app/side-view.js`, ≤ 150 LOC); thin wiring in `dashboard.html`.
- Net non-test diff targets: backend ≤ +150 LOC, frontend ≤ +200 LOC.

---

## v2+ Roadmap (Future Reference — Out of Scope for v1)

**[TODO]**

1. **Read-only Agent + `--fork-session` (True Deep Mode)**: Run a read-only tool-using agent (`Read`/`Grep`/`Glob`, no writes) or `--fork-session` from an idle item's session without mutating the original session.
2. **Rich Promote (`→ Add Step` / `→ Spin off Task`)**: Convert a converged side thread directly into a prefilled `blast bb add` step on the current task, or spin off an unrelated finding into a new task.
3. **One-click Learning Extraction (`+ Mem`)**: Distill a finding from any item or side answer into a structured `Memory` preview (`constraint` / `decision` / `postmortem`) and write to cross-project LTM (`events.jsonl`).
4. **On-demand Mid-task `Checkpoint`**: Trigger a `checkpoint` sidetask anytime to emit a structured progress/handoff card (`author = planner`, `type = checkpoint`) without closing the task.
5. **Diff Hunk-level Review Assist**: Target specific lines/hunks in `Changes` for risk/test-gap questions and promote confirmed issues directly into implementer feedback.
6. *(Long-term)* **Project-agnostic Orchestrator Bot**: A persistent cross-project meta-planner with continuous memory that dispatches concrete single-repo tasks into Blast.
