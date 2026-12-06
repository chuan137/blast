# Turn Continuations & Multi-Turn Item Outputs

Status: built (t62); its rules now live in the canonical docs below. Unifies how items suspend, resume, and accumulate git diffs across multiple turns while preserving the semantic boundary between internal delegation (`YIELD`) and external input (`HUMAN_REPLY`, `WAKE`). Updates [item-state.md](item-state.md), [item-threads.md](item-threads.md), [step-outputs-and-diff.md](step-outputs-and-diff.md), and [interactive-planner.md](interactive-planner.md). Implementation plan: [turn-continuations-plan.md](turn-continuations-plan.md).

> **状态说明（t111）**：本文是已实现的历史设计，正文不重写。`yielding` 存储状态、continuation 合并规则（§3.1、§3.2）、`HUMAN_REPLY` 与 `YIELD` 的区分仍有效。被取代的是“yield 驱动 review 和返工”的示例：t101（[form-role-fields.md](form-role-fields.md)）用 `type: role` 字段取代了跨角色 yield，review 在 report 后自动委派，fail 时带 `<handoff_return>` resume implementer。本文未覆盖 `delegating` / `handoff` 这第三种 continuation（`work.handoff`，`runner.py:384`）。行号引用已过期。

---

## 1. Problem

Live execution on `blast/t61` exposed three splits between an item's two multi-turn paths — external `HUMAN_REPLY` (`p1-impl` Turn 1 → Turn 2) and internal `YIELD` (`p1-review` Turn 1 → child `p1-review/queued-turn-fix` → Turn 2):

> 已被取代：此处的 `p1-review` → 子项 `queued-turn-fix`（reviewer yield implementer）是历史示例。现在 `reviewer` 的 `yields_to` 是 `(reviewer, human)`，引擎拒绝该写法（`blackboard.py:2016`）；review 返工由 implementer 的 `review` role 字段 + `<handoff_return>` 完成，见 [form-role-fields.md](form-role-fields.md)。

1. **`YIELD` suspension is reconstructed by scanning records instead of stored on the board.** `ITEM_UPDATED` stores `reply`, `queued`, and `wake` (`core/items.py:588`), but `YIELD` only increments `yields` (`core/items.py:693`). Both `yield_return()` (`core/items.py:978-986`) and `hooks._yielded()` (`harness/hooks.py:32-39`) still scan `entries` indices (`_last_index(entries, YIELD, key) > _last_start(entries, key)`), breaking the single-source-of-truth invariant of [item-state.md](item-state.md).
2. **Continuation branches are mutually exclusive and drop data when combined.** When a person replies while an item waits on yielded children (or queues a reply on a run that also calls `YIELD`), `runner.py:353-362` branches on `elif work.get("yielded") is not None` *before* `elif turn:` (ignoring `reply.fresh`), whereas `prompting.py:469-474` returns `reply_lines` *before* checking `yielded` — **silently dropping the yielded children's results** on session resume.
3. **Turn 2 overwrites Turn 1's per-item git diff.** `runner._record_git` (`agents/runner.py:332, 627-646`) captures `base = gitsnap.tree(cwd)` at the start of *each* run and overwrites `refs/<task>/<key>.diff`. On `t61/p1-impl`, Turn 1 implemented Phase 1 across 20 files and Turn 2 answered a queued reply (`t61.5`) across 2 files — overwriting `refs/t61/p1-impl.diff` and `step_gits` (`prompting.py:85-90`) with only Turn 2's delta (and wiping `step_gits` to zero files whenever a follow-up turn edits nothing, while `dashboard.py:266-270` keeps a separate ad-hoc loop).

---

## 2. Core Model

Upper-level user/agent verbs keep their distinct lifecycle roles; inside the engine, every turn after Turn 1 is driven by one composable **`TurnInput`** continuation pipeline and produces one cumulative item output.

```text
Item lifecycle (1 Item = 1 Deliverable):
  [Turn 1] ──(needs sub-work before finishing: YIELD)──► children settle ──┐
     │                                                                     ▼
     └──(person speaks during run or after done: HUMAN_REPLY)────────► [TurnInput] ──► [Turn 2] ──► REPORT (done)
     └──(harness wakes persistent director: WAKE)────────────────────┘
```

| Concept | Role in Item Lifecycle | Board Record | Stored State (`ITEM_UPDATED`) | Consumed / Cleared |
|---|---|---|---|---|
| **`YIELD`** | Structured suspension *before* formal completion: spawns child items (`parent = key`) and waits for `_children_settled`. | `YIELD` + child `ITEM`s | `yields + 1`, `yielding = rid` | Next non-comment `AGENT_STARTED` (`yielding: null`), or terminal `REPORT` / `BLOCKED` (not `queued`) / `DROP` |
| **`HUMAN_REPLY`** | External push input: queues behind an active run or reopens a `done` / `blocked` item in its warm session. | `HUMAN_REPLY` | `reply = rid`, `queued = bool(run)` | Non-queued `REPORT` / `BLOCKED`, `WAKE`, or `DROP` |
| **`WAKE`** | Harness wake on a persistent director item (`planner` / `chair`). | `WAKE` | `wake = why`, `final = bool` | Person's `HUMAN_REPLY` (or next turn completion) |

**No synthetic `HUMAN_REPLY` record is written when yielded children settle.** Child items already own their `ITEM` and `REPORT` records on the board; writing a fake reply message would duplicate child summaries in `bb show` and Subthread views and misclassify the parent's resumed `REPORT` as post-completion discussion rather than primary output. Instead, `item.yielding` feeds the engine's continuation pipeline directly alongside `item.reply` and `item.wake`.

---

## 3. Rules & Mechanics

### 3.1 Stored `yielding` State (`core/items.py`, `harness/hooks.py`)

Add `yielding` (`Optional[str]`, the id of the active `YIELD` record awaiting resume) to `STATE_FIELDS`:

| Event | Condition | `yielding` Transition |
|---|---|---|
| `YIELD` | `state` in `open`, `running` | `yielding = event["id"]`, `yields = yields + 1` |
| `AGENT_STARTED` | `not is_comment_run(event)` | `yielding = None` (the starting run consumes the yield return) |
| `AGENT_STARTED` | `is_comment_run(event)` | unchanged |
| `REPORT` / `BLOCKED` | `not cur.get("queued")` | `yielding = None` (covers CLI `/blast` completion without `AGENT_STARTED`) |
| `WAKE` / `DROP` | any valid state | `yielding = None` |

- **`yield_return(task, key)`**: reads `folded(task)[key].get("yielding")` directly. When truthy and `run` is `None` (no non-comment run is currently open), returns `branch_returns(task, key)` (`{child_key: {summary, refs, form}}`); otherwise returns `None`. Record-index scanning (`_last_index` vs. `_last_start`) is deleted.
- **`hooks._yielded(task, key)`**: checks `bool(folded(task)[key].get("yielding"))` while the item's current run is open (`folded(task)[key].get("run")` set), instead of scanning `entries` after `last_start`.
- **Director queued-reply turn reset**: when a reply queued behind a running director (`planner` / `chair`) finishes that run (`AGENT_FINISHED` with `cur.get("queued")`), `yields`, `wake`, and `final` reset for the person's turn while `yielding` stays intact if the run yielded children that have not settled yet — the director still waits for `_children_settled` before starting its next turn with both inputs.

### 3.2 Composable `TurnInput` Continuation Pipeline (`harness/admit.py`, `agents/runner.py`, `agents/prompting.py`)

An item run has pending continuation input when `yielded is not None` (`yield_return`) and/or `reply` is a pending reply (`reply.get("pending") and reply.get("ran")`):

1. **Attempt accounting (`core/items.py`, `harness/admit.py`, `harness/runs.py`)**:
   - Any run carrying `work.reply` or `work.yielded` is a continuation turn (`_is_reply_turn` → renamed/aliased cleanly) and does **not** increment `attempts` or trip `item_retry_gate`.
   - `AGENT_STARTED.work` records both `"reply"` and `"yielded"` whenever both are present on the same turn.
2. **Unified session selection (`agents/runner.py`)**:
   - Single continuation rule when `turn` (pending reply after a prior run) or `yielded is not None`:
     - If `reply` is present and `reply.get("fresh")` is true: start a new session (`resume = False`), regardless of whether `yielded` is also present.
     - Otherwise, look up `last_session(entries, spec.name, cwd, item=assignment.item, failed=True)`.
     - If found: `resume = True` with that `session_id`.
     - If not found: when `turn` is true (a person replied expecting session continuity without `fresh`), fail fast with `subtype="resume_failed"`; when only `yielded` is present, fall back to a fresh session carrying the full item brief plus `yield_lines(yielded, False)`.
3. **Composable prompt assembly (`agents/prompting.py`)**:
   - In `worker_prompt(ctx)` (and `director_prompt(ctx)` when a director resumes from `blast bb yield` alongside a `HUMAN_REPLY`):
     - When `ctx.resume` is true and continuation inputs are present, concatenate all active continuation sections in causal order instead of returning early on the first match:
       1. `yield_lines(yielded, True)` (when `yielded is not None`)
       2. `reply_lines(reply, True)` (when `reply` is pending on a prior run)
     - When `ctx.resume` is false (fresh run), full item/task context is followed by `reply_lines(reply, False)` and `yield_lines(yielded, False)` as today.

### 3.3 Cumulative Per-Item Git Diff (`agents/gitsnap.py`, `agents/runner.py`, `core/items.py`, `dashboard.py`)

1. **Turn capture vs. Item deliverable (`runner._record_git`)**:
   - At launch, record `turn_base = gitsnap.tree(cwd)`. Look up the item's previous finished non-comment run's `git` record (`prev_git`), if any.
   - At finish, capture `turn_snap = gitsnap.snapshot(cwd, turn_base)` (what this turn alone changed).
   - Compute the **item-level cumulative git summary & diff** written to `refs/<task>/<name>.diff` and `AGENT_FINISHED.data.git`:
     - **`N = 0` (single turn, or first turn of item)**: `prev_git` is `None`. Behaviour is identical to today: `turn_snap` is written to `refs/<task>/<name>.diff` when `files` is non-empty, and `pin_refs` pins `pre = turn_base, post = tree`.
     - **Contiguous multi-turn (`prev_git["tree"] == turn_base`)**: no other item modified `cwd` between turns (the standard queued/follow-up `HUMAN_REPLY` case, such as `t61/p1-impl`). Compute `gitsnap.snapshot(cwd, prev_git["base_tree"])` (`T_0 → T_n`):
       - Produces one exact unified diff from the item's initial tree `T_0` to its latest tree `T_n` (net reverts cancel out; if Turn 2 edited 0 files, `T_0 → T_n` preserves Turn 1's exact diff and `diff_ref`).
       - Also store `turn_files: len(turn_snap["files"])` on `data.git` so per-turn inspection knows whether the latest turn touched files.
     - **Disjoint multi-turn (`prev_git["tree"] != turn_base`)**: an intervening item (such as a yielded child `implementer`) modified `cwd` between this item's turns (`T_1 → T_1'`). Diffing `T_0 → T_n` would falsely attribute the child's changes to the parent. Instead:

> 已被取代：“yielded child `implementer`” 只是说明 disjoint diff 的例子。现行 yield 只剩 chair → discussant、implementer → explorer 和 `bb ask`；规则本身仍有效。
       - If `turn_snap["files"]` is empty: carry forward `prev_git` unchanged (keeping `prev_git["diff_ref"]`, `files`, `added`, `deleted`, and updating `tree = turn_snap["tree"]` only in turn metadata, not `prev_git["tree"]` if empty, or merging non-empty turn snapshots).
       - If both `prev_git["files"]` and `turn_snap["files"]` are non-empty: merge file stats by `path` (`added` / `deleted` summed, status preserved) and write the combined per-turn patches (`prev_diff + "\n" + turn_diff` deduplicated by disjoint hunks or sequential patch sections) to `refs/<task>/<name>.diff`, while keeping per-turn diffs at `refs/<task>/<name>.turn-<n>.diff`.
2. **Single reader across CLI, Prompts, and Dashboard**:
   - Extract one `item_gits(entries)` helper (used by `prompting.step_gits`, `cli`, and `dashboard.items_view`) returning each item's latest cumulative `git` dict.
   - Delete `dashboard.py:266-270`'s separate `pair_runs` git-merging loop.

---

## 4. End-to-End Scenarios & `N = 0`

| Scenario | State & Continuation | Resulting `REPORT` & `git` |
|---|---|---|
| **`N = 0`: 1 turn, 0 replies, 0 yields** | `yielding = None, reply = None` → 1 run (`attempts = 1, turns = 1`). | `result` = Turn 1 `REPORT`; `refs/<task>/<key>.diff` = `T_0 → T_1` (absent if 0 files changed). |
| **Queued `HUMAN_REPLY` (`t61/p1-impl`)** | Turn 1 edits 20 files; human sends `t61.5` (`queued = True`); Turn 1 writes `t61.6` (ignored by `result`); Turn 1 finishes (`queued = False`); Turn 2 starts with `work.reply = "t61.5"` (`attempts = 1, turns = 2`), edits 2 files, writes `t61.7`. | `result = "t61.7"`; contiguous `T_0 → T_2` writes all 21 net changed files to `refs/t61/p1-impl.diff`; downstream `p1-review` sees full diff. |
| **Follow-up `HUMAN_REPLY` with 0 edits** | Item `done` (`T_0 → T_1`, 5 files); human asks a question via `reply`; Turn 2 answers in `REPORT` without touching files (`T_1 → T_1`). | Contiguous `T_0 → T_1` keeps all 5 files and `refs/<task>/<key>.diff` in `step_gits`, `bb show`, and Dashboard. |
| **`YIELD` to child implementer (`t61/p1-review`)** | `p1-review` Turn 1 edits 0 files, calls `YIELD` (`yielding = "t61.8"`); child `queued-turn-fix` edits 2 files (`refs/t61/p1-review_queued-turn-fix.diff`); `p1-review` resumes (`yielding` cleared on `AGENT_STARTED`), edits 0 files, writes `t61.11`. | Child keeps its 2-file diff; `p1-review` has 0 changed files (`N = 0` clean: no diff badge on reviewer) and `result = "t61.11"`. |
| **`YIELD` + `HUMAN_REPLY` together** | `p1-review` yields child (`yielding = "t61.8"`); while child runs, human posts `HUMAN_REPLY` (`reply = "t61.9"`) on `p1-review`. Once child finishes, `p1-review` becomes `ready`. | Single Turn 2 starts with `work = {yielded: [...], reply: "t61.9"}`, `yielding` cleared; prompt includes **both** child results and human reply; `reply.fresh` honoured if set. |

> 已被取代：上表最后两行的 `p1-review` yield implementer 是历史示例，现不可行（reviewer 不能 yield implementer）。disjoint 多轮 diff 与 `YIELD` + `HUMAN_REPLY` 的合并规则仍有效；review 返工改走 `review` 字段 + `handoff`。

---

## 5. Simplifications & Removals

- **Deleted in `blast/core/items.py`**: record-order scan `_last_index(entries, YIELD, key) <= _last_start(entries, key)` inside `yield_return()` (and `_last_start` if unused elsewhere).
- **Deleted in `blast/harness/hooks.py`**: record-slice scan `entries[last_start + 1:]` in `_yielded()`.
- **Deleted in `blast/agents/runner.py` & `blast/agents/prompting.py`**: mutually exclusive `elif yielded ... elif turn` and early-return `if reply: return ...` branches that shadowed one another.
- **Deleted in `blast/dashboard.py`**: duplicate `pair_runs` git-selection loop (`dashboard.py:266-270`), unified on one shared `item_gits` helper.
