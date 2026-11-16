# Work items: implementation plan

Status: done. T1 to T9 are one commit each on branch `work-items`; differences from this plan
are listed under *As built* in the design. Design: [work-items.md](work-items.md). Not covered here:
[nested-work-items.md](nested-work-items.md) and the *Swarm* additions.

## Ground rules

- One task is one commit (or a short series). The test suite is green after each task.
- Record the test baseline before T1 (`uv run pytest tests -q`); every task returns to it.
- T1 to T3 only add code. T4 switches the scheduler. The old plan code stays importable, unused,
  until T8 deletes it.
- No migration and no feature flag: there are no production boards.
- `blast/core` must not import `blast/harness` or `blast/agents` (`tests/test_module_boundaries.py`).

## Task order

| Task | Depends on | Changes behaviour |
|---|---|---|
| T1 Records and item state | — | no |
| T2 Engine writes | T1 | no |
| T3 Gates on items | T1 | no |
| T4 Scheduler on items | T2, T3 | yes: scan runs items |
| T5 Task handler `planned` | T4 | yes: planner is an item |
| T6 Agent surface | T5 | yes: prompts, CLI, Stop hook |
| T7 People | T6 | yes: new CLI commands, dashboard |
| T8 Delete the plan machinery | T7 | no |
| T9 Flows as compilers | T8 | yes: `fixed` task kind |

T4 and T5 are tested with fake agents (`tests/fake_agent.py`). Real agents work from T6 on.

---

## T1. Records and item state

Goal: items exist as records, and their state is a pure function of the board.

- `blast/core/common.py`
  - Add message actions `ITEM`, `DROP`, `RETRY`, `HOLD`, `RELEASE`, `APPROVE` to `MESSAGE_ACTIONS`.
  - Add `kind` and `approve` to the fields of `TASK_CREATED` (optional, defaults `planned` and
    `none`).
- New `blast/core/items.py`, pure functions only
  - `Item` (frozen dataclass): `key`, `title`, `role`, `model`, `after`, `max_attempts`, `final`,
    `approve`, `payload`, `group`.
  - `items_of(entries) -> dict[key, Item]`.
  - `item_state(task, key, running) -> done | dropped | blocked | running | ready | waiting`,
    rows in the order of the *Terms* table.
  - `waits_on_person(task, key)`: `after` all done, and a `human` item or an unapproved `approve`
    item.
  - `held(task)`: last `HOLD` has no `RELEASE` after it.
  - `over_budget(task)`: reuse `plans.run_cost` against `max_cost_usd`.
  - `ready(task, running) -> list[Item]`: over budget returns only `final` items.
  - `idle(task, running) -> bool`.
  - `why_idle(task) -> Why(kind, blocked, basis_id)`: `blocked` filled for every kind.
  - `validate_add(task, items, *, roles, from_handler) -> list[Item]`: the rules of *Harness API*
    (`:` and `@` in keys, unknown or dropped `after`, cycles, limits, director roles, same key with
    different content). Returns the items that are new.
  - `dependants(task, keys) -> set[key]`: transitive, for `drop`.
  - `ItemLimits`: items per task, planner items per task. Start with 50 and 10.
- Tests: new `tests/test_items.py`
  - One test per state row, and the first-match order.
  - A `human` or `approve` item with a blocked dependency does not keep the task from idle.
  - `why_idle`: each kind; `blocked` is filled on `over_budget`.
  - `validate_add`: each rejection; an identical item is skipped.

Done when: `test_items.py` passes and nothing else changed.

## T2. Engine writes

Goal: every item record is written by one engine method that validates under the board lock.

- `blast/core/blackboard.py`
  - `declare_task`: accept `kind` and `approve`.
  - `add_items(task, items, *, author, from_handler=False) -> list[key]`: `validate_add`, one
    append.
  - `drop_items(task, keys, reason, *, author)`: one `DROP` naming the keys and their dependants.
  - `retry_item`, `approve_item`, `hold_task`, `release_task`: validate the item's state first
    (`RETRY` only on blocked, `APPROVE` only on an item waiting for approval).
  - `report_item(task, key, summary, *, items, drop, retry, close, refs, author)`
    - Worker role: `items`, `drop`, `retry`, `close` must be empty.
    - Director role: needs `items`, `retry` or `close`; `retry` names blocked keys only.
    - Set `approve` on emitted items from the task's `approve` setting (`writes`, `all`).
    - Any director REPORT: `RETRY` for the keys in `retry`, `DROP` for every other blocked item
      and its dependants. Read the blocked set from the board, not from the payload or the role.
    - Write `REPORT`, `ITEM`s, `DROP`, `RETRY`s and `RESOLVE_TASK` in one append.
  - `block_item(task, key, reason, *, author, validate=None)`: replaces `block_step`; keep the
    `validate` callback the scheduler uses.
  - `reply_task`: take an item key and `reject`; a reject writes `BLOCKED`.
  - `claim_run` / `start_run`: take `item` and write it on `AGENT_STARTED`; stop writing
    `STEP_START` when `item` is given.
- `blast/core/runs.py`: `pair_runs(entries, item=...)`.
- `blast/agents/runs.py`: `active_runs(..., item=...)`; `running_keys(entries, now, alive)`.
- Tests: `tests/test_blackboard.py`, `tests/test_runs.py`
  - `report_item` atomicity: a validation error writes nothing.
  - Approval is applied by the engine, not by the caller.
  - `drop_items` takes dependants; a second identical `add_items` writes nothing.
  - Two processes adding the same key (extend `tests/test_concurrency.py`).

Done when: items can be added, run-claimed, reported and dropped through the engine, with no
scheduler involved.

## T3. Gates on items

Goal: gates take an `Item` and the running set, and know nothing about steps or planners.

- `blast/agents/runner.py` (`RoleSpec`): add `writes: bool` and `directs: Optional[str]` (the task
  kind it directs). `implementer` writes; `planner` directs `planned`.
- `blast/harness/runs.py`: `attempts_for_item(entries, key)`, counted since the item's last
  `RETRY`, billing errors excluded. Keep the old functions until T8.
- `blast/harness/admit.py`
  - `Gate = Callable[[Item, Task, frozenset[str]], Verdict]`.
  - `deps_gate`: skip when the item is not in `ready(task, running)`. Add verdict kind `skip`.
  - `writer_gate(roles)`: defer when a running key has a writing role.
  - `retry_gate`: one rule, `attempts_for_item >= item.max_attempts or role limit`.
  - `roles_gate`, `throttle_gate`, `budget_gate`: signature only.
- Keep the old gates working for `decision.py` until T8: add the new gates beside them
  (`item_gates(...)`), do not change the old ones.
- Tests: `tests/test_admit.py`
  - Second writer deferred when the first is only in `running` (no `AGENT_STARTED` yet).
  - Retry count restarts after `RETRY`; a `--blocked` end is not an attempt.

Done when: `run_gates(item_gates, item, task, running)` gives the verdict table of the design.

## T4. Scheduler on items

Goal: the scan is the reconciler of *Control loop*.

- `blast/harness/scheduler.py`
  - `RunKey = (project, task, item key)`.
  - `scan` per open task, under `_scan_lock`
    - `reconcile_runs`, then `running = running_keys(...) | reserved keys`.
    - Stop runs whose item is dropped (terminate the process, `finish_run` with outcome `dropped`).
    - `if idle(task, running)`: `apply(task, handler.on_idle(...))`, reload the task.
    - `for item in ready(task, running)`: `start(task, item, running)`.
  - `start(task, item, running)`: gates, `Slots` lease, revalidate under the board lock, launch
    the worker thread, add the key to `running`. A deny writes `block_item`.
  - `apply(task, result)`: items go to `add_items(from_handler=True)`, `Close` to `resolve_task`.
    Check the batch rules of *Task handler*; on a violation write a `HARNESS_STEP` error and skip
    the task until a later record.
  - Rescan the task when a run ends (`_wake.set()` exists; keep it).
  - Remove `_decision`, `_intent_is_active`, `BlockIntent` handling, `decision_for`, `block`.
  - `submit` and `launch`: take an item key instead of `step` / `RunIntent`.
- `blast/harness/calls.py`: `AgentCall` and `Effect` carry the item key.
- `blast/agents/runner.py`: `RunAssignment.item` replaces `plan_id` / `step_id`; set `BLAST_ITEM`.
- Until T5 exists, use a stub handler in tests that returns fixed items.
- Tests: rewrite `tests/test_scheduler.py` on items
  - A handler's item starts in the same scan that found the task idle.
  - Two ready writers: one starts, one is deferred.
  - A failed run is retried, then blocked by `retry_gate`.
  - A dropped running item is stopped.
  - A crash between `add` and `start` loses nothing (rebuild the scheduler on the same board).

Done when: a task with hand-added items runs to completion under the scanner with fake agents.

## T5. Task handler `planned`

Goal: the planner is an item the task handler adds on idle.

- New `blast/harness/handlers.py`
  - `TaskHandler` protocol, `Why`, `Close`, `TASK_HANDLERS`, `task_handler(task)`.
  - `planned.on_idle(task, why)`
    - Close when `why.blocked` has a planner item or the planner-item limit is reached:
      `BUDGET_LIMITED` when over budget, else `ABANDONED`.
    - Otherwise one item: key `planner@<basis_id>`, role `planner`, `why` in the payload, `final`
      on `over_budget`.
  - Handlers are pure; the scheduler catches what they raise (T4 `apply`).
- `blast/core/blackboard.py` (`report_item`): a `final` item's REPORT must be `close`.
- Tests: new `tests/test_handlers.py`, plus scheduler tests with a fake planner
  - `start`, `drained`, `stuck`, `over_budget` each add the right item.
  - A blocked `final` planner closes the task instead of adding another.
  - A replayed firing with the same `basis_id` adds nothing.
  - End to end with fakes: planner emits two items, they run, planner closes.

Done when: an auto task goes from declared to RESOLVED with a fake planner and fake workers.

## T6. Agent surface

Goal: real agents work on items.

- `blast/cli/__init__.py`
  - `blast bb report`: `--item` (default `$BLAST_ITEM`), `--blocked --reason`, and for directors
    `--items FILE|-`, `--drop`, `--retry`, `--close STATUS`. Validation errors go to stderr with a
    non-zero exit so the agent corrects them in the same run.
  - Remove the `--step` flag and `BLAST_STEP`.
  - `blast bb show`: for an item run, print the item, its payload and the REPORTs of its `after`
    items.
- First prompt (`blast/agents/roles.py`, `blast/reviewer/role.py`)
  - Build it from the item: title, payload, `after` REPORTs. No "read it with `blast bb show`" turn.
  - Planner: `why` (kind, blocked items with reasons), the existing item keys and states, spend.
- Prompts (`blast/prompts/`)
  - `planner/plan_task.md`, `planner/plan_turn.md`: REPORT with `items` / `drop` / `retry` /
    `close`; flat keys; when to retry and when to replace.
  - `explorer/step.md`, `reviewer/review_step.md`, `step_task.md`: end with `report`, or
    `report --blocked` when the success criterion cannot be met.
  - Remove `PLANNER_REASONS`; the text comes from `why`.
- `blast/harness/hooks.py`: one rule for a run with `BLAST_ITEM`: block the stop while the item has
  no REPORT and no BLOCKED. Keep the branch for tasks driven by hand.
- Tests: `tests/test_cli.py`, `tests/test_roles.py`, `tests/test_reviewer.py`
  - Director REPORT round trip through the CLI; each validation error message.
  - A worker REPORT with `--items` is refused.
  - The prompt contains the `after` reports.
  - Stop hook: owed, reported, blocked.

Done when: `tests/integration` runs a real planner and explorer on an item task.

## T7. People

Goal: a person steers a task with the same records.

- `blast/cli/__init__.py`
  - `blast bb add TITLE --role R [--key K] [--after K,..] [--model M]` on a task.
  - `blast bb approve [KEY]`, `blast bb reject [KEY] --reason`, `blast bb reply [KEY]`: without a
    key, use the only item waiting on a person, else list them and fail.
  - `blast bb drop KEY.. --reason`, `blast bb retry KEY`, `blast set --run paused`,
    `blast set --run running` (these were `bb hold` / `bb release`).
  - `blast bb declare`: `--kind`, `--approve none|writes|all`.
  - `blast bb ls` / `show`: item states; list items that are blocked or waiting on a person first.
- `blast/dashboard.py`, `blast/static/dashboard.html`: items by state, grouped by `group`; drop the
  stage view.
- `blast/skills` (blast-blackboard skill) and `blast/prompts/wrap/session_start.md`: the new
  commands.
- Tests: `tests/test_cli.py`, `tests/test_dashboard.py`, scheduler tests
  - `approve: writes`: the writer waits after its dependencies are done, starts on `APPROVE`.
  - Reject one item of a batch, approve another.
  - A gated item with a blocked dependency: the task goes stuck without a human answer.
  - Hold stops new starts and the task handler; release resumes.

Done when: the six rows of the *People* table each work from the CLI.

## T8. Delete the plan machinery

Goal: one path left.

- Delete
  - `blast/harness/decision.py`, `blast/flows/plan.py`, `tests/test_decision.py`,
    `tests/test_cli_plan.py`.
  - In `blast/core/plans.py`: `plan_state`, `plan_status`, `normalize_stages`, `Step`, `Stage`,
    `Plan`, `StepState`, `PlanState`, stage limits. Move what remains (`run_cost`, `is_auto_task`,
    role constants) to `core/items.py` and delete the file if empty.
  - In `blast/core/blackboard.py`: `record_plan`, `start_step`, `report_step`, `block_step`,
    `plan_status`.
  - In `blast/core/common.py`: `PLAN`, `STEP_START`.
  - In `blast/harness/runs.py`: `attempts_since_progress`, `attempts_for_step`.
  - In `blast/harness/admit.py`: the old gate signatures.
  - CLI: `blast bb plan`, `blast bb block`.
- Update `docs/design/planner.md` with a pointer to `work-items.md`; fix `blast/harness/__init__.py`
  exports and module docstrings.
- Check: `grep -rn "stage\|StepRef\|PlannerReason\|BLAST_STEP\|STEP_START" blast` finds nothing
  that is not about deliberation turns.

Done when: the grep is clean and the suite is green.

## T9. Flows as compilers

Goal: `seq` / `par` / `retry` produce items; `when` / `switch` are decided on idle.

- `blast/flows/combinators.py`: replace the threads with compile functions
  - `compile(flow, prefix) -> list[Item]`; keys from the structure (`review/par.1/b`).
  - `seq`, `par` set `after`; `retry(x, n)` sets `max_attempts`.
- `blast/harness/handlers.py`: handler `fixed`
  - The task names a registered flow (`flow` field at declare time).
  - On idle: walk the flow past what is on the board, evaluate the next `when` / `switch` on the
    reports, return that branch's items up to the next branch point.
  - No items left: close RESOLVED (drained), ABANDONED (stuck), BUDGET_LIMITED (over budget).
- `blast bb declare --kind fixed --flow NAME`; a flow registry keyed by importable name.
- Decide the open question on generator flows (`flows/driver.py`, `Scheduler.own`): delete, or keep
  for scripted runs. Default: delete.
- Tests: rewrite `tests/test_flows.py`, `tests/test_flow_steps.py`
  - `seq(a, par(b, c), d)` compiles to the expected `after` graph; adding twice is a no-op.
  - `seq(a, when(p, b, c), d)`: one idle per branch point.
  - A restart in the middle of a flow continues from the board.

Done when: a `fixed` task runs a registered flow to RESOLVED and survives a scheduler restart.

---

## Not in this plan

- `single` task kind, rolled-up board views, `blast bb ready` (nested-work-items.md).
- Triggers, mid-run `add`, `CLAIM`, cross-task `after`, worktrees (*Swarm*).
- Deliberation as a task kind.
