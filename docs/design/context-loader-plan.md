# Board as Context Loader — Implementation Plan

**[PARTIAL]**（planner 已有变化摘要，缺少 worker 地图、决策轨迹、自动 LTM 和四层一致性验收。）

代码依据：[blast/agents/prompting.py](../../blast/agents/prompting.py) · [blast/cli/comm.py](../../blast/cli/comm.py)。

Design spec: [context-loader.md](context-loader.md).
Independent of [interactive-planner-plan.md](interactive-planner-plan.md) (Phase 1 & 2 work even before Spec 1 lands; Decision Trail would pick up `planner` `HUMAN_REPLY` / `REPORT` records once Spec 1 is live).

---

## Phase 1: Task Map & Decision Trail in `item_work` / `worker_prompt`

**[PARTIAL]**（有 changed 和上游摘要，缺少 worker 地图与决策轨迹。）

**Goal:** Give workers (and `blast bb show --item`) compact visibility into sibling items and between-step decisions, and remove `N = 0` filler.

| File | Changes |
|---|---|
| `blast/agents/prompting.py` | In `item_work()`: include `"report"` (latest `REPORT` id) on each entry of `work["items"]`; compute `work["decisions"]` (latest `CHECKPOINT` + last `DECISION_TRAIL_MAX = 4` settled director turns since that checkpoint); compute `work["since_last_planner"]` (items changed since the director's previous `AGENT_FINISHED`). Add pure formatters `task_map_lines()`, `decision_lines()`, and `delta_lines()`. Update `after_lines()` to return `[]` when `after` is empty (delete `"It waits for no other item."`). Wire `task_map_lines` and `decision_lines` into `worker_prompt()` (fresh runs only), and `delta_lines` into resumed `director_prompt()`. |
| `blast/cli/comm.py` | In `_show_item()`: render `task_map_lines` and `decision_lines` using the exact same helpers as `worker_prompt()` so CLI and worker context stay 1:1. |

**Verification:**
```bash
uv run pytest tests/test_prompting.py tests/test_cli.py
```
Add tests covering:
- Worker with non-`after` sibling items receives a compact Task Map with `REPORT` IDs, excluding itself, dropped items, and items already shown in `after`.
- `N = 0` single-item task omits `after`, Task Map, and Decision Trail sections completely.
- Task with `CHECKPOINT` or prior director turns injects bounded Decision Trail (capped at 4 turns, 1-line summaries).
- Resumed planner receives `since_last_planner` delta when workers ran since its last turn, and omits it when nothing changed.

---

## Phase 2: Bounded, Gated LTM Retrieval (`relevant_memories`)

**[TODO]**

**Goal:** Automatically surface relevant project long-term memories into fresh agent runs and `bb show`, replacing the unfiltered `< 50` dump.

| File | Changes |
|---|---|
| `blast/core/engine.py` | Add `relevant_memories(query, *, repo=None, top_k=5) -> List[Dict[str, Any]]`: fast-exits `[]` when `events.jsonl` is absent or `0` active memories exist in `repo` scope (never loading the embedder); otherwise runs `query_memories(query, filter_repo=repo, top_k=top_k, gate=True)` wrapped in exception handling so embedder failures degrade to `[]`. Refactor `get_task_turn_context()` to call `relevant_memories()` instead of the `< 50` `memory_md_scope` dump. |
| `blast/agents/prompting.py` | Accept optional `ltm: Sequence[Mapping[str, Any]] = ()` on `item_work()` (stored as `work["ltm"]`). Add `ltm_lines(ltm)` formatter (`- e_... [category] summary`, omitted when empty). Render `ltm_lines` on fresh `worker_prompt()` and fresh `director_prompt()` only (never on `--resume` turns). |
| `blast/harness/scheduler.py` | When building `item_work()` for a **fresh** run (no resumable session), query `eng.relevant_memories(query, repo=proj.repo, top_k=5)` where `query` combines `item.title`/`item.goal` + `task.title`/`task.goal` (or `task.title`/`task.goal` for director) and pass `ltm=...` into `item_work()`. Pass `ltm=()` on resumed runs. |
| `blast/cli/comm.py` | In `cmd_show` and `_show_item`: load bounded LTM via `eng.relevant_memories()` by default; add `--no-ltm` flag to skip; keep `--ltm` as a compatible alias. Render via `ltm_lines()`. |

**Verification:**
```bash
uv run pytest tests/test_memory.py tests/test_engine.py tests/test_prompting.py tests/test_scheduler.py tests/test_cli.py
```
Add tests covering:
- Empty memory store returns `[]` without instantiating `embedder`.
- Irrelevant memories are filtered out by the relevance gate (`N = 0` → no LTM section in prompt).
- Relevant memories appear in fresh `worker_prompt`, fresh `director_prompt`, and `bb show --item`, and are omitted on `--resume` turns.
- Embedder exception degrades cleanly to `[]` without failing scheduling or CLI output.

---

## Phase 3: Cross-Surface Parity Verification

**[TODO]**

**Goal:** Confirm identical context across CLI `bb show --item`, background worker prompt, and Planner prompt on a realistic multi-step task.

- Run a paired snapshot test comparing `worker_prompt()` output against `blast bb show <task> --item <key>` output for the same item (verifying identical Task Map, Decision Trail, Upstream, and LTM sections).
- Verify total prompt overhead on a 10-item task with 5 LTM hits stays compact (< 2,500 chars across Layers 3 + 4 combined).
- Update `docs/design/step-outputs-and-diff.md` (*Agent context*) in place if needed so all context-layer references match `prompting.py`.
- Run full test suite:
```bash
uv run pytest
```
