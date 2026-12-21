# Board as Context Loader: Unified Task Context & Memory Assembly

**Historical proposal.** The current [handoff protocol](../agent-cli.md#hand-off-a-task) shares [task context](../../blast/agents/context.py) across roles and the CLI. Workers receive decisions and explicit inputs. They can look up sibling cards and document summaries on demand. The prompt carries this as one `<materials>` list with Decisions, Changes, Materials and History sections (t187), not as separate `<changes>`, `<decisions>` and `<task_index>` blocks. The five-layer model and automatic memory retrieval below describe the original proposal.

This proposal extends the existing upstream and planner context. Complements [interactive-planner.md](interactive-planner.md) and [step-outputs-and-diff.md](step-outputs-and-diff.md). Implementation plan: [context-loader-plan.md](context-loader-plan.md).

---

## 1. Problem

A blackboard's highest-leverage job is not just scheduling steps — it is **loading the right context into every agent run and human session, without bloating prompts or losing prior decisions**. Today, Blast assembles context across three disconnected code paths, leaving real gaps whenever work happens interactively:

1. **Workers are blind to sibling items outside `after`.** `item_work()` (`prompting.py:60-65`) already builds `work["items"]` (every item's state, 1-line summary, and diff stat), but `worker_prompt()` never renders it — only `director_prompt()` does. In step-by-step interactive work, adding step 3 without chaining `--after` to every earlier item hides prior findings unless the agent guesses to run `blast bb show`.
2. **Task-level decisions never propagate to workers.** Conclusions reached between steps (a `CHECKPOINT`, or a human↔planner discussion from [interactive-planner.md](interactive-planner.md)) are not injected into `worker_prompt()`. Only `task.summary` (`said:`) is passed, and `CHECKPOINT` is only read by the legacy `get_task_turn_context()` path (`engine.py:124-129`).
3. **Long-Term Memory (LTM) is captured automatically, never loaded automatically.** `get_task_turn_context()` has an LTM loader (`engine.py:145-171`), but neither `worker_prompt()` nor `director_prompt()` calls it — `blast mem query` is 100% pull-only. Worse, `get_task_turn_context()` dumps up to 49 unfiltered memories (`memory_md_scope`) whenever a repo has `< 50` entries, instead of using the calibrated hybrid relevance gate already in `query_memories()`.

---

## 2. Core Model: Five-Layer Progressive-Disclosure Context

**[PARTIAL]**（已有声明与上游报告，决策轨迹和自动检索待实现。）

Every consumer — background worker, Planner, and interactive CLI session (`blast bb show <task> --item <key>`) — receives the **same layered context envelope** assembled by `item_work()` + `prompting.py`. Detail is front-loaded only for immediate dependencies; everything else is a compact, ID-addressable index for pull-on-demand via `blast bb ref`.

| Layer | Content | Loaded for | Disclosure level | Omitted when `N = 0`? |
|---|---|---|---|---|
| **1. Declaration** | Task (`title`, `goal`, `constraints`, `refs`, `said`) + Item (`title`, `goal`, `constraints`, `refs`, creator-locked `form` inputs) | All fresh runs & `bb show` | Full | Empty optional fields omitted |
| **2. Direct Upstream (`after`)** | Each direct predecessor's `summary` (`title` + `points`), `diff:` ref + stats, filled `form`, `handoff:`/`refs:` | Workers (for `item.after`); Planner (via Layer 3 + delta) | Commit-style summary + form; diffs pull-only | Yes (`It waits for no other item.` removed when `after` is empty) |
| **3. Task Map & Decision Trail** | **(a) Task map:** other items on the task (1-line takeaway, state, `REPORT` id, diff stat), excluding items already shown in Layer 2.<br>**(b) Decision trail:** latest `CHECKPOINT` (if any) + last `N` task-level human↔planner turns (1-line summary + record id). | Workers, Planner (fresh), `bb show --item` | 1-line index per item/turn; full text via `blast bb ref <id>` | Yes (omitted if no sibling items / no decisions) |
| **4. Relevant LTM** | Top `K = 5` gated hybrid matches from `query_memories()` scoped to the project's repo(s) | Workers (fresh), Planner (fresh), `bb show` | 1-line `- e_... [category] summary` | Yes (omitted when 0 pass relevance gate or memory store empty) |
| **5. Pull-on-Demand Evidence** | Step diffs (`refs/<task>/<key>.diff`), attachments (`refs/<task>/<file>`), full records (`blast bb ref <id>`), broader LTM (`blast mem query "..."`), project skills (`t60`) | All roles on demand | Never inlined automatically | — |

**Resumed sessions (`ctx.resume == True`)** do **not** repeat Layers 1–4. They receive only:
- The triggering delta: the new `HUMAN_REPLY` (with `@item` / `[[ref]]` expansion), `yield_return`, or (for the Planner) the **item-state delta** since the Planner's previous turn (`items_since_last_turn`).

---

## 3. Rules & Mechanics

**[PARTIAL]**（只有恢复 planner 时的 changed_items 已落地。）

### 3.1 Task Map for Workers (`prompting.py`)

**[PARTIAL]**（item_work 收集 items，缺少在 worker 首轮渲染地图的 helper。）

`item_work()` already produces `work["items"]` with `key`, `title`, `role`, `state`, `result`, and `git`. Extend each entry with `report` (latest `REPORT` message id, e.g. `t60.7`) so workers can pull the full record or form directly.

- **`task_map_lines(items, *, self_key, after_keys, director_keys)`**:
  - Filters out `self_key`, items already expanded in Layer 2 (`after_keys`), `dropped` items, and the `planner` item (whose turns live in the Decision Trail).
  - Formats each remaining item in 1 line (plus optional `diff:` stat):
    ```text
    Other items on this task (`blast bb ref <id>` for full report/form):
    - `explore` (explorer, done, t60.7): Skills need skillOverrides off for unlisted skills
        diff: refs/t60/explore.diff (0 files)  # omitted when no diff
    - `spike` (explorer, done, t60.11): Tested --settings merge with Stop hook
    ```
  - Hard cap: at most **15** most recent non-dropped sibling items (if more exist, prepend `... N earlier items omitted; run blast bb show`).

### 3.2 Task Decision Trail (`prompting.py`, `core/items.py`)

**[TODO]**

Captures the "why" settled *between* steps so workers never lose conversational context:

- **Sources (in board order):**
  1. Latest `CHECKPOINT` message on the task (if present): `checkpoint <id>: <summary.title>` + its `points`.
  2. Settled task-level conversation turns on the persistent `planner` item (after the latest `CHECKPOINT`, if any): pairs of `HUMAN_REPLY` (person's decision/instruction) and `REPORT` (planner's conclusion), capped to the **last 4 turns** (`DECISION_TRAIL_MAX = 4`).
- **Compact format (`decision_lines`):**
  ```text
  Task decisions & discussion (`blast bb ref <id>` for detail):
  - t60.10 (human): Use project.json skills list with skillOverrides: off; keep default unchanged.
  - t60.11 (claude-planner): Agreed on project.json `skills` array; queued `impl`.
  ```
- **Deduplication rule:** For an item whose creator was a `planner` turn, the immediate `goal` and `constraints` already tell it *what* to do; the Decision Trail prints only each turn's single-line `summary.title` (never repeating `--items` payloads or full points), keeping total overhead under ~600 characters.

### 3.3 Bounded, Gated LTM Loading (`core/memory.py`, `core/engine.py`, `agents/prompting.py`)

**[TODO]**

Replace ad-hoc `< 50` memory dumping with one shared helper `engine.relevant_memories(query, *, repo=None, top_k=5)`:

1. **Fast zero-cost exit:** If `events.jsonl` does not exist or the project's repo scope has `0` active memories in the fold cache, return `[]` immediately **without loading the embedder**.
2. **Query construction:**
   - For a **task / Planner**: `f"{task.title}. {task.goal}"` (plus top 3 `constraints` if `goal` is short).
   - For a **worker item**: `f"{item.title}. {item.goal}. {task.title}"` so retrieval prioritizes memories relevant to the specific step (e.g. `urllib3 Retry` or `skillOverrides`), not just broad task framing.
3. **Gated hybrid ranking:** Calls `query_memories(query, filter_repo=repo, top_k=5, gate=True)` using the existing calibrated disjunctive gate (`cos >= 0.35 or idf_cov >= 0.40`). Memories below the relevance gate are excluded — **no unrelated memories ever leak into prompts**.
4. **Failure isolation:** Any embedder/IO error logs a debug warning and returns `[]`; context loading never blocks or fails an agent run.
5. **Rendering (`ltm_lines`):**
   ```text
   Relevant long-term memory (`blast mem query "..."` for more):
   - e_4a9f12 [constraint] Never reuse CHECKPOINT for periodic progress; it truncates task context.
   - e_8c201b [decision] Project-level agent config lives in project.json beside env.
   ```
6. **Where it runs:**
   - **Scheduler (`scheduler.py`)**: populates `work["ltm"]` when building `RunAssignment` for **fresh** runs (`not resume`); passes `[]` on resumed runs.
   - **CLI (`blast bb show <task> --item <key>` and `blast bb show <task>`)**: calls the exact same `relevant_memories()` helper (with proposed `--no-ltm` opt-out if someone wants offline/instant raw output; `--ltm` stays accepted as a no-op alias for compatibility).

### 3.4 Resumed Planner Delta (`prompting.py`)

**[DONE]**

The planner's `work["changed"]` contains deduplicated item keys with REPORT or BLOCKED entries since the start of its last successful non-comment run. A resumed reply selects the matching items and emits `<changed_items>` when there are changes. The `<materials>` list (`blast/agents/manifest.py`) points at their report files. See `item_work` and `_director_reply_prompt` in `blast/agents/prompting.py`.

## 4. Scenarios & `N = 0` Walkthroughs

**[PARTIAL]**（场景中的自动检索和 CLI 四层展示仍待实现。）

### Scenario A: Interactive step-by-step task (`t60`)

**[PARTIAL]**（上游报告已注入，缺少自动记忆和决策轨迹。）

1. `explore` runs fresh: receives Layer 1 (task + item declaration) + Layer 4 (any gated LTM hits on `ISOLATION` / `project.json`). Layers 2 and 3 are empty → omitted cleanly.
2. User chats with `planner`: *"Let's go with `project.json` `skills` + `skillOverrides: off`, add `impl`."*
   - `planner` resumes with `since_last_planner` (`explore` done, `t60.7`) + user message.
3. `impl` runs fresh (even if user forgot `--after explore`!):
   - Layer 1: task + `impl` declaration.
   - Layer 3a (Task Map): `- explore (explorer, done, t60.7): Skills need skillOverrides off...` → `impl` immediately knows `t60.7` exists and can `blast bb ref t60.7`.
   - Layer 3b (Decision Trail): `- t60.10 (human): Use project.json skills list...` → `impl` sees the human's exact architectural decision.
   - Layer 4 (LTM): gated project constraints (e.g. how `projects.py` serializes settings).

### Scenario B: Cold task with zero history & zero LTM (`N = 0`)

**[PARTIAL]**（单项可运行，未实现规划中的空记忆快速路径。）

- Single quick item `Fix typo in README`, empty memory store:
  - Layer 1: Task + Item declaration.
  - Layers 2, 3a, 3b, 4: **all omitted** (no `(none)`, no empty headers, no `It waits for no other item.` filler). Prompt stays minimal and fast.

### Scenario C: CLI `/blast` parity

**[TODO]**

- An interactive agent (Claude Code / Antigravity) runs `blast bb show t60 --item impl`.
- It sees the **exact same 4 layers** (Declaration, Upstream, Task Map + Decision Trail, Relevant LTM) that a background worker receives — no second divergent view to maintain.

---

## 5. Explicit Simplifications & Deletions

**[PARTIAL]**（尚未统一 CLI 与 worker 的地图和 LTM 格式化。）

- **Delete the `< 50` unfiltered `memory_md_scope` dump** in `blast/core/engine.py:153-156` (`get_task_turn_context`) — replaced everywhere by bounded, gated `relevant_memories(..., top_k=5)`.
- **Delete the `"It waits for no other item."` filler line** in `blast/agents/prompting.py:339` (`after_lines`) — return `[]` when `after` is empty (`N = 0` clean).
- **Unify `bb show` and `item_work` context formatting** — one shared formatter family in `blast/agents/prompting.py` (`task_map_lines`, `decision_lines`, `ltm_lines`) feeds `worker_prompt`, `director_prompt`, and `cli/__init__.py` (`_show_item` / `cmd_show`).
- **Keep domain skills orthogonal (`t60`)**: per-project `skills` loading stays in `projects.py` + `roles.py` and composes cleanly on top of this context envelope without coupling to `prompting.py`.
