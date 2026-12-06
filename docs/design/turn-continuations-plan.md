# Turn Continuations & Multi-Turn Item Outputs — Implementation Plan

Design spec: [turn-continuations.md](turn-continuations.md).

> **状态说明（t111）**：本计划已实现。其中没有 yield 驱动 review 的断言；`delegating` / `handoff` 这种 continuation 见 [form-role-fields.md](form-role-fields.md)，不在本计划内。
Target baseline: lands after `blast/t61` ([interactive-planner.md](interactive-planner.md)) so `yielding`, `reply`, and `wake` share one transition table and continuation pipeline from day one. Each phase is independently testable and leaves `pytest` green (including `tests/shadow.py` replay checks).

---

## Phase 1: Stored `yielding` State & Composable `TurnInput` Pipeline

**Goal:** Store `yielding` in `ITEM_UPDATED` (eliminating record-order scans) and unify `yielded` + `reply` (+ `wake`) continuation handling across `items.py`, `hooks.py`, `runner.py`, and `prompting.py`.

| File | Changes |
|---|---|
| `blast/core/items.py` | Add `"yielding"` to `STATE_FIELDS`. Update `next_state`: set `new["yielding"] = rid` on `YIELD`; clear `new["yielding"] = None` on non-comment `AGENT_STARTED`, non-queued `REPORT` / `BLOCKED`, `WAKE`, and `DROP` (keep `yielding` intact on `AGENT_FINISHED`, including when a director resets `yields`/`wake`/`final` for a queued reply). Rewrite `yield_return(task, key)` to read `folded(task).get(key)` (`it.get("yielding") and not it.get("run")`) and return `branch_returns(task, key)` without scanning `entries`. Delete `_last_start` if no longer referenced. |
| `blast/harness/hooks.py` | Replace `_yielded(t, key)` entry-slice scan with a direct check on `folded(t).get(key)` (`bool(it.get("yielding"))` while the open run matches). |
| `blast/agents/runner.py` | Collapse the separate `elif work.get("yielded") is not None:` and `elif turn:` session-selection branches (`runner.py:353-362`) into one continuation block: honour `reply.get("fresh")` even when `yielded` is present; resume `last_session(..., item=assignment.item, failed=True)` when available; fail fast with `subtype="resume_failed"` only when `turn` requires a missing session without `fresh` (falling back to a fresh session when only `yielded` is set). Record both `work["reply"]` and `work["yielded"]` on `AGENT_STARTED` when both exist. |
| `blast/agents/prompting.py` | In `worker_prompt(ctx)` (`prompting.py:469-475`) and `director_prompt(ctx)`, replace the early return on `reply` with composable continuation assembly: when `ctx.resume` is true, emit `yield_lines(yielded, True)` followed by `reply_lines(reply, True)` whenever both are present. |

**Verification:**
```bash
uv run pytest tests/test_item_transitions.py tests/test_item_shadow.py tests/test_items.py tests/test_hooks.py tests/test_prompting.py tests/test_runner.py
```
Add tests covering:
- `YIELD` writes `yielding: <id>` in `ITEM_UPDATED`; child settle makes item ready with `yield_return`; non-comment `AGENT_STARTED` clears `yielding: None` (comment turn does not); CLI `REPORT` without `AGENT_STARTED` clears `yielding: None`; `tests/shadow.py` passes on all boards.
- `YIELD` + `HUMAN_REPLY` (both while waiting on children and queued before `YIELD`): single resumed turn carries both `work.yielded` and `work.reply`, prompt contains both child returns and the person's reply, and `reply.fresh=True` starts a fresh session with both sections.

---

## Phase 2: Cumulative Per-Item Git Diffs & Canonical Doc Consolidation

**Goal:** Preserve cumulative per-item git diffs across multi-turn items without absorbing intervening child/sibling edits, unify the git summary reader across CLI/prompts/Dashboard, and fold the landed rules into canonical design docs.

| File | Changes |
|---|---|
| `blast/agents/gitsnap.py` | Add helper `merge_snapshots(prev, prev_diff, cur, cur_diff)` for the disjoint multi-turn case (`prev["tree"] != cur["base_tree"]`), merging file stats by `path` and concatenating non-empty turn diffs cleanly. |
| `blast/agents/runner.py` | Before launch, inspect the item's latest finished non-comment run's `git` summary (`prev_git`). In `_record_git`: (1) when `prev_git` is `None`, write single-turn snapshot as today; (2) when `prev_git["tree"] == base` (contiguous turns of the same item), snapshot directly from `prev_git["base_tree"]` to current working tree (`T_0 → T_n`), writing the full net diff to `refs/<task>/<name>.diff` and pinning `pre = T_0, post = T_n`; (3) when `prev_git["tree"] != base` (intervening step modified `cwd`), preserve per-turn diff at `refs/<task>/<name>.turn-<n>.diff` when non-empty and combine only this item's own changes into `refs/<task>/<name>.diff` (carrying `prev_git` forward unchanged if the latest turn changed 0 files). |
| `blast/agents/prompting.py` & `blast/dashboard.py` | Centralize per-item git lookup in `step_gits` / `item_gits(entries)` so `prompting.py`, `cli`, and `dashboard.py` read the exact same cumulative `git` summary; delete the duplicate `pair_runs` git loop in `dashboard.py:266-270`. |
| `docs/design/item-state.md`, `item-threads.md`, `step-outputs-and-diff.md` | Fold `yielding` in `ITEM_UPDATED`, composable continuation turns, and cumulative multi-turn item diffs directly into the canonical tables in place (no chronological errata). |

**Verification:**
```bash
uv run pytest tests/test_gitsnap.py tests/test_runner.py tests/test_prompting.py tests/test_dashboard.py tests/test_cli.py
```
Add tests covering:
- Contiguous 2-turn item (Turn 1 edits files A & B; queued/follow-up `HUMAN_REPLY`; Turn 2 edits file C, or edits 0 files): `refs/<task>/<key>.diff`, `step_gits`, `bb show`, and `/api/state` all report the full `T_0 → T_2` diff (A, B, C; or A, B when Turn 2 edits nothing).
- Disjoint 2-turn item across `YIELD` (parent Turn 1 edits nothing or file A; yielded child edits file B; parent Turn 2 edits nothing or file C): child diff holds B, parent diff holds only its own changes (empty when parent edited nothing, A+C when parent edited both) and never absorbs B.
