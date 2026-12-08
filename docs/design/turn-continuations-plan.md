# Turn Continuations & Multi-Turn Item Outputs — Implementation Plan

**[DONE]**

代码依据：[blast/core/items.py](../../blast/core/items.py) · [blast/agents/runner.py](../../blast/agents/runner.py)。

Design spec: [turn-continuations.md](turn-continuations.md).

> **状态说明（t111）**：本计划已实现。其中没有 yield 驱动 review 的断言；`delegating` / `handoff` 这种 continuation 见 [form-role-fields.md](form-role-fields.md)，不在本计划内。
Target baseline: lands after `blast/t61` ([interactive-planner.md](interactive-planner.md)) so `yielding`, `reply`, and `wake` share one transition table and continuation pipeline from day one. Each phase is independently testable and leaves `pytest` green (including `tests/shadow.py` replay checks).

---

## Phase 1: Stored `yielding` State & Composable `TurnInput` Pipeline

**[DONE]**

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

**[DONE]**

见 [连续回合与中间夹有其他写项时的 diff 归属规则](step-outputs-and-diff.md#multi-turn-items-one-cumulative-diff-per-item)。
