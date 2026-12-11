# Work items

**[PARTIAL]**（工作项已落地，跨任务依赖、外部领取租约和派生队列索引仍属规划。）

代码依据：[blast/core/items.py](../../blast/core/items.py) · [blast/harness/scheduler.py](../../blast/harness/scheduler.py)。

The work-item scheduler is implemented. It replaced the plan/stage/planner machinery in `blast/core/plans.py`,
`blast/harness/decision.py`, `blast/harness/plan_harness.py` and `blast/flows/plan.py`, all deleted.
See [Item state](item-state.md) for the stored fields and their transitions.
Follow-up: [nested-work-items.md](nested-work-items.md).

## Goal

A board that people watch and steer, with agents working on it automatically or with approval.

The harness treats all work the same way: an **item** is a step to finish, with a role and
dependencies. Nothing in admission, the scanner or the scheduler knows what a plan, a stage or a
planner is. The planner stays as an agent role; its special-case code in the harness goes. A person
uses the same records as the agents: they can add, approve, reject, drop, retry and hold work.

## Before (retired plan and stage model)

**[DEPRECATED]**

The old design (deleted) ran plans as stages of parallel steps, driven by `decision.next_steps`
and `flows/run_plan`, with seven planner triggers. A person could only answer a planner's `ask`.
See git history before the `work-items` merge.

## Principles

**[DONE]**

- **The board is the only source of truth.** Items, results and closing are board records. No
  job queue or database: the "queue" is a query over the board (see *No job database*).
- **Two verbs.** `add` declares work; `start` runs it. Agents, flows and people only add. The
  scanner starts. A crash loses nothing, because everything that matters is already on the board.
- **One way in.** Everything that runs goes through `start` and the gates, including work a
  task handler or a person adds.
- **People use the same records.** Approval is a record on the item, rejection is a block. There
  is no separate human channel for the harness to interpret.

## Terms

**[DONE]**

An item has a task-local key, role, parent and dependencies. A role-less container groups a branch. An item record declares work, and `ITEM_UPDATED` carries changes to its stored fields. A ready item is eligible for admission. See [Item state](item-state.md#item-fields) for field ownership and [Work-item forms](work-item-forms.md) for how reports route work.

An ITEM declares a Markdown `input_prompt`, optional `input_form` and `output_form` sections, and typed `refs`. The first nonempty prompt line supplies the headline. Creator values stay locked. The executor supplies the output, including when a person answers a card. Task metadata retains its own title, goal and constraints. The reader folds old item declarations and flat forms in memory. Each task message or autonomous wake creates a distinct top-level director item as described in [Interactive planner](interactive-planner.md).

## Board records

**[DONE]**

见 [消息、事件和任务设置，工作项的状态转换见 item-state.md](board-messages-events.md#design)。

## Harness API

**[DONE]**

The public item writes are on the engine's blackboard mixin in `blast/core/blackboard.py`. A worker reports or yields against its assigned item. A director may route steps through its report. Admission, asynchronous calls and outcomes are defined in [Agent calls and flows](agent-calls-and-flows.md#behaviour).

## Control loop

**[DONE]**

The scheduler scans runnable tasks and dispatches ready items through the admission gates. A role-less container closes mechanically when its branch returns. A human item waits for an answer. The scheduler consults route stops while siblings run and the idle handler once the task is idle. See [Branch routing](branch-routing-and-waterfall.md) and [Blocked items](blocked-item-report.md).

## Task handler

**[DONE]**

见 [每轮独立的 director、on_idle 和分支唤醒](interactive-planner.md)。

## People

**[DONE]**

见 [各状态下的人工回复与结算](item-threads.md#reply-semantics)。

## The planner as items

**[DONE]**

见 [每轮独立的 director 项及其消息、唤醒和结项](interactive-planner.md)。

## Flows

**[DONE]**

A task can select a registered flow. At idle, `_flow_idle` waits on a blocked item or dead end, returns the next compiled items, closes a completed flow RESOLVED, or closes an over-budget flow BUDGET_LIMITED. For the two flow APIs see [Agent calls and flows](agent-calls-and-flows.md#behaviour).

## Swarm

**[PARTIAL]**（按任务隔离 worktree 已有，触发器、外部领取和跨任务 after 尚待实现。）

A later goal is to use the board as the bus for an agent swarm: many agents that coordinate by
reading and writing records. Work items come first; the swarm parts are added on top. This section
records what the swarm needs and where this design would get in its way.

Two levels:

- **Coordinated swarm**: one scheduler on one machine starts many agents. This design supports it
  once triggers and mid-run `add` exist.
- **Independent workers**: agents in other processes or on other machines take ready items
  themselves. This needs claims on the board and is the case *No job database* names.

Added later, each as its own step:

| Addition | What it is |
|---|---|
| triggers | a pure function from a new record to items, passed to `add`; keys carry the record id, so a second firing is a duplicate; no director items |
| mid-run `add` | an agent adds items during its run; no director items |
| `CLAIM` record | a lease with expiry on an item; `start` becomes one claimer among several |
| cross-task `after` | an item waits for an item of another task |
| worktree isolation | more than one writing item at a time |

**Possible blockers in this design.** 1 and 3 need care during the work-item build, and 2 is
resolved; the rest can wait.

| # | Issue | Blocks | What to do |
|---|---|---|---|
| 1 | `running` is not board state. It comes from `active_runs` with `pid_alive`, which only works on the scheduler's machine. | independent workers | Now: `ready` and `idle` take the set of running keys as an argument and read nothing else outside the board. Later a `CLAIM` lease supplies that set. |
| 2 | A `close` while other items run. | — | Ordinary director closure waits for queued instructions. A mandatory budget close records cancellations. |
| 3 | Keys have no reserved separator for a task. | cross-task `after` | Now: `add` rejects `:` in keys, so `task:key` stays free. |
| 4 | "Agents never call `add`": output is only accepted in the REPORT that ends the run. | mid-run publishing | Later: relax the rule. `add` already validates, so it is a new caller, not a new path. |
| 5 | The task handler fires only on idle; nothing reacts to a single record. | event-driven work | Later: triggers. They call `add` and need no change here. |
| 6 | The writer gate allows one writing item per task, and the tree is shared by every task in the same directory. | parallel writers | Built (opt-in): `--worktree` runs a task's items in `.worktrees/<task>` on branch `blast/<task>` (`blast/harness/worktree.py`); the writer gate stays per task and `max_per_cwd` counts per worktree, so worktree tasks write in parallel. |
| 7 | One `SchedulerLock` per BLAST_HOME; appends are serialised with `flock` on the board file. Safe for many processes on one machine, not across machines. | independent workers on several machines | Later: the database case in *No job database*. |
| 8 | Every scan replays the task's board; a swarm writes far more records. | throughput | Later: the derived index in *No job database*. |
| 9 | Item limits and `approve` are per task. A swarm can hit the limit quickly, and `approve: all` makes a person the bottleneck. | throughput | Later: tune limits; prefer `approve: writes`. |

Rules that keep the swarm possible while building work items:

- `ready`, `idle`, `why_idle` and the gates read only their arguments. Process state (`Slots`,
  PID checks) stays in the scheduler.
- `add` is the only way to create items, whoever calls it.
- Task messages and harness wakes create top-level director items under the task lock.
- Runs are keyed by item key, so a claim can attach to an item later without a schema change.

## No job database

**[PARTIAL]**（现有单调度器通过锁取得所有权，独立领取租约与持久派生索引仍是规划。）

A SQL job queue would give indexed scans and transactional claims, but makes two sources of truth
that a crash can split. Claims and crash recovery are already covered: one `SchedulerLock` per
BLAST_HOME, `Slots` leases, board revalidation before launch, and `reconcile_runs`. Runs take
minutes, so the scan cost does not matter yet.

If scans get slow, add SQLite as a **derived index**: updated on append, rebuildable by replaying the
board, deletable at any time. A database as the source of truth is only worth it for several
schedulers across machines.

## Deleted

**[DEPRECATED]**

- `flows/plan.py` (`run_plan`); the threads in `flows/combinators.py` (they become compile functions)
- `planner_due`, `_planner_reason`, `PlannerReason`, `StepRef`, `RunIntent`, `BlockIntent`, `Decision`
- `STEP_START`, `attempts_since_progress`, `BLAST_STEP` (replaced by `BLAST_ITEM`)
- stages, `next`, `escalate`, `PlanState.stage_index`, `plan_status` stage fields
- in `core/plans.py`: `plan_state`, `normalize_stages`, and the stage limits in `PlanLimits`
- `harness/plan_harness.py` (the uncommitted draft), folded into `ready`/`idle`/`why_idle`

## Build order

**[DONE]**

The order it was built in (history):

1. Records and item state as pure functions in `blast/core/items.py`.
2. Engine writes: `add`, `drop`, the item REPORT, runs keyed by item.
3. Gates on `Item`: `deps_gate`, `writer_gate`, `retry_gate` by item key.
4. Scheduler on `Item`: `start`, `apply`, the reconciler scan.
5. Task handler `planned`.
6. Agent surface: `blast bb report` for workers and directors, prompts, the Stop hook.
7. People: `human` items, approval, CLI for add, drop, retry and hold; dashboard by item state.
8. Delete `PLAN`, stages, `decision.py`, `run_plan`.
9. Flows as compilers (`seq`, `par`, `retry`), then `when` and `switch` in the `fixed` handler.

## Open questions

**[TODO]**

Per-item limits are implemented in `ItemLimits`. A person's message can wake the persistent planner. Generator flows remain available. Future proposals include approval policy for trigger-created items, reminders for human items, and a deliberation task kind.

## As built

**[DONE]**

The original branch replaced the stage-based planner. Later changes moved from minted director keys to the persistent director and from legacy approval states to human items. [Interactive planner](interactive-planner.md) and [Work-item forms](work-item-forms.md) describe the live contracts. The CLI parser remains in `blast/cli/parser.py`.
