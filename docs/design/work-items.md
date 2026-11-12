# Work items

Status: design, not built. Replaces the plan/stage/planner machinery in `blast/core/plans.py`,
`blast/harness/decision.py`, `blast/harness/plan_harness.py` and `blast/flows/plan.py`.

## Goal

A board that people watch and steer, with agents working on it automatically or with approval.

The harness treats all work the same way: an **item** is a step to finish, with a role and
dependencies. Nothing in admission, the scanner or the scheduler knows what a plan, a stage or a
planner is. The planner stays as an agent role; its special-case code in the harness goes. A person
uses the same records as the agents: they can add, approve, reject, drop, retry and hold work.

## Today

- `decision.next_steps` turns plan state into `RunIntent`s with `step: StepRef` or
  `planner: PlannerReason`. Seven planner triggers (`plan`, `reply`, `over_budget`, `finish`,
  `escalated`, `stage_done`, `failed`) and a priority rule decide which comes first.
- Gates read `intent.step.step_id` / `.plan` (`retry_gate`), a denied step becomes a
  `BlockIntent` (`admit_decision`), and the scheduler reads `intent.step` for run keys, active-run
  checks, `submit(step=...)` and blocks.
- Plans are stages run in order, each a set of parallel steps; `next` moves between stages.
- `flows/run_plan` drives one task as a loop over `decision_for`, alongside the scan loop.
- A person can only answer a planner's `ask`.

Any new kind of work therefore touches `decision`, `admit` and the scheduler.

## Principles

- **The board is the only source of truth.** Items, results and closing are board records. No
  job queue or database: the "queue" is a query over the board (see *No job database*).
- **Two verbs.** `add` declares work; `start` runs it. Agents, flows and people only add. The
  scanner starts. A crash loses nothing, because everything that matters is already on the board.
- **One way in.** Everything that runs goes through `start` and the gates, including work a
  supervisor or a person adds.
- **People use the same records.** Approval is an item, rejection is a block. There is no separate
  human channel for the harness to interpret.

## Terms

- **item**: one unit of work on a task. Fields: `key` (unique within the task), `title` (one line
  for people), `role`, `model`, `after` (keys it waits for), `max_attempts`, `close_only`,
  `payload` (role-specific, opaque to the harness). Stored as an `ITEM` message. Whether an item
  writes the working tree comes from its role, not from the item.
- **item state**, derived from the board:

  | state | meaning |
  |---|---|
  | `reported` | has a REPORT, or an accepting HUMAN_REPLY |
  | `dropped` | named in a DROP |
  | `blocked` | has a BLOCKED with no RETRY after it |
  | `running` | has an active run |
  | `ready` | none of the above, every `after` key reported, role is not `human`, task not held |
  | `pending` | anything else: waiting for dependencies or for a person |

- **over budget**: the task's run cost has reached its `max_cost_usd`. Read from the board. An
  over-budget task has no ready items except `close_only` ones.
- **idle**: a task with no running items, no ready items, no pending `human` items, and not held.
- **supervisor**: per-task-kind object that decides what happens when a task goes idle.
- **expander**: any item whose result adds more items. The planner is an LLM expander; a flow's
  `when`/`switch` is a Python expander.

## Board records

| Action | Kind | Fields | Written by |
|---|---|---|---|
| `ITEM` | msg | key, title, role, model, after, max_attempts, close_only, payload, group (display only) | `harness.add` |
| `REPORT` | msg | item key, summary, optional `items` and `drop` (expander output), optional `close` | the run, through the harness |
| `BLOCKED` | msg | item key, reason | a denying gate, the run, or a rejecting HUMAN_REPLY |
| `HUMAN_REPLY` | msg | item key, text, `reject` (default false) | a person; settles a `human` item |
| `DROP` | msg | item keys, reason | a person, or the harness for an expander's `drop` |
| `RETRY` | msg | item key | a person |
| `HOLD` / `RELEASE` | msg | reason | a person |
| `RESOLVE_TASK` | msg | status, summary, learnings | `harness.apply(Close)` |

`STEP_START`, `AGENT_STARTED`, `AGENT_FINISHED` stay as they are, keyed by item.

Removed: `PLAN` (and its decisions `plan`, `next`, `escalate`, `ask`, `done`, `give_up`), stages,
`stage_index`. No migration: there are no production boards.

A task gets `kind` (default `planned`) and `approve` (default `none`), set at declare time. `kind`
selects the supervisor; `approve` is described under *People*.

## Harness API

```python
add(task, items) -> list[str]          # validate, one atomic append
start(task, item) -> Future[Effect]    # deps gate, then roles/retry/writer/throttle/budget gates,
                                       # reserve, launch; a refusal is an Effect (deferred/denied/skipped)
apply(task, result)                    # supervisor result: items -> add, Close -> RESOLVE_TASK, None -> nothing
drop(task, keys, reason)               # DROP for the keys and every item that depends on them
```

`add` validates: known roles, a model the role allows, no `:` in keys, `after` keys exist (on the board or in the
batch), no cycles, item limits per task. An item identical to one already on the board is skipped,
so adding twice is safe. The same key with different content is an error.

Expander output:

- The agent submits its REPORT through the CLI. The CLI validates `items`, `drop` and `close`
  and returns the error to the agent, which corrects it in the same run. A run that ends without
  a valid REPORT is a failed attempt; the retry gate blocks the item when attempts run out.
- The harness writes the REPORT together with the new ITEMs, the DROP or the RESOLVE_TASK in one
  append. Agents never call `add` themselves.
- The harness prefixes the keys an expander emits with the expander's key
  (`planner@41/review`), so two rounds cannot collide.
- A planner REPORT must carry `items` or `close`. A REPORT with neither is invalid.

Gate verdicts:

| gate | verdict | effect |
|---|---|---|
| `deps_gate` (item is not ready) | skip | nothing written |
| `roles_gate`, `retry_gate` | deny | BLOCKED with the reason |
| `writer_gate`, `throttle_gate`, scheduler `budget_gate` | defer | item stays ready, tried on a later scan |

The task budget is not a gate. It is part of `ready` (see *over budget*), so that an over-budget
task goes idle and its supervisor can close it. The scheduler-wide cap (`budget_usd`) stays a
deferring gate and never makes a task idle.

## Control loop

The scanner is a reconciler: it observes the board and acts to move each task forward.

```python
for task in open_tasks():              # auto tasks in EXPLORING, as today
    items = ready(task)
    if items:
        for item in items:
            harness.start(task, item)
    elif idle(task):
        harness.apply(task, supervisor(task).on_idle(task, why_idle(task)))
```

- When a run ends, the scheduler rescans that task. Nothing registers back: the board is the
  registry. The periodic scan picks up records written by other processes (a person's CLI).
- Dependencies are one pure function, `ready(task)`. The scanner uses it to find candidates;
  `start` checks it again as the first gate (`deps_gate`), because `start` has other callers and the
  board may have changed since the scan.
- An item whose dependency is blocked stays pending until the task is idle; the supervisor then
  sees the block in `why.blocked`. The supervisor does not fire while other branches are running.
- A failed run writes no REPORT, so its item is ready again and is retried until `retry_gate`
  denies it. Attempts are counted per item key since its last RETRY; billing errors do not count.

## Supervisor

```python
class Supervisor(Protocol):
    def on_idle(self, task: Task, why: Why) -> Sequence[Item] | Close | None: ...

def supervisor(task) -> Supervisor:
    return SUPERVISORS[task.get("kind", "planned")]
```

`why_idle(task)` returns `Why(kind, blocked, basis_id)`. The first matching row wins:

| kind | situation |
|---|---|
| `over_budget` | the task is over budget |
| `stuck` | some item is blocked; `blocked` lists them with their reasons |
| `drained` | every item is reported or dropped |
| `start` | the task has no items |

`basis_id` is the task's last board entry id. Supervisors put it in the keys of the items they
add (`planner@<basis_id>`), so a second firing on the same state is a duplicate that `add` skips.

Supervisors are pure: they read their arguments and return a value. If one raises, the harness
writes a HARNESS_STEP error and skips the task until another record is appended after that error.

Built in:

- **`planned`** adds one planner item with `why` in its payload.
  - On `over_budget` the item is `close_only`: it is exempt from the task budget and its REPORT
    must be `close`.
  - On `stuck`, when the planner reports, the harness drops the items in `why.blocked` and their
    dependants in the same append. The planner adds again, under new keys, what it still wants.
  - It closes the task ABANDONED instead when `why.blocked` contains a planner item, or when the
    task has reached its limit of planner items. This is what ends a planner that keeps failing.
- **`fixed`** closes the task: RESOLVED when drained, ABANDONED when stuck, BUDGET_LIMITED when over
  budget.

## People

A person watches the board and acts on it with the same records the harness uses.

| A person wants to | Record | Effect |
|---|---|---|
| answer or approve | `HUMAN_REPLY` on a `human` item | the item is reported; its dependants become ready |
| reject | `HUMAN_REPLY` with `reject` | the harness writes BLOCKED with the reply as reason; the task goes stuck when idle |
| add work | `ITEM` through `add` | runs through `start` and the gates like any item |
| cancel work | `DROP` | the items and their dependants are dropped; a running item is stopped |
| try a blocked item again | `RETRY` | the block is cleared and the attempt count restarts |
| pause a task | `HOLD`, then `RELEASE` | nothing new starts and the supervisor does not fire; running items finish |

- A HUMAN_REPLY without an item key goes to the task's only pending `human` item. With several
  pending, the CLI asks which one.
- `human` items are never started: `ready` excludes them. They sit pending until a person replies,
  and they keep the task from going idle.
- A plain message from a person does not interrupt running work. The next planner item reads it.
  To change course at once, hold the task and drop or add items.

**Approval.** A task's `approve` setting makes agents semi-automatic:

| `approve` | effect |
|---|---|
| `none` | expander output runs as soon as it is ready |
| `writes` | items with a writing role wait for approval |
| `all` | every item an expander emits waits for approval |

The harness applies it when it writes an expander's REPORT: it adds one `human` item
(`<expander key>/approve`) and puts it in the `after` of the gated items. The planner cannot skip
it, because the planner does not write the items. Items a person adds are not gated.

**Reading the board.** Every item has a `title` written for people; keys are for the harness. The
dashboard shows item state from the table in *Terms*, and lists what waits for a person first.

## The planner as items

| Before | After |
|---|---|
| no plan yet: `plan` | `start`: the supervisor adds a planner item |
| `stage_done` | `drained`: the supervisor adds a planner item |
| `failed` | `stuck`: the supervisor adds a planner item with the blocked list |
| `over_budget` | `over_budget`: a `close_only` planner item |
| decision `plan` with stages | REPORT with `items`; a stage becomes items with shared `after` |
| decision `next` | gone: dependencies replace stages |
| decision `ask` | REPORT with items `[human q, planner after q]`; HUMAN_REPLY reports `q` |
| decision `done` / `give_up` | REPORT with `close` |
| decision `escalate` (manager) | gone |
| `max_plans` | a limit on planner items per task |
| `max_writes_per_stage = 1` | writer gate: at most one running item with a writing role per task |
| `planner_due` (hooks, CLI hints) | the running planner item's `why` payload |

## Flows

Flows are an authoring layer above `add`. The scanner never sees them.

- `seq`, `par` and `retry` compile to items when the flow is added: `seq(a, par(b, c), d)` gives
  `a`, then `b` and `c` after `a`, then `d` after `b, c`; `retry(x, n)` sets `max_attempts`.
- Keys come from the flow's structure (`review/par.1/b`), so adding the same flow again is a no-op.
- `when` and `switch` compile to a `fn` item: a registered Python function that returns the items
  of the chosen branch (an expander). The board stores the function's registered name, so it must
  be importable and stable across restarts.
- A `fn` item goes through `start` like any item. It runs in the scheduler process, takes no slot,
  and passes only `deps_gate` and `retry_gate`. An exception is a failed attempt.

Flows are optional. The planner plus `after` covers everything that runs today.

## Swarm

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
| triggers | a pure function from a new record to items, passed to `add`; keys carry the record id, so a second firing is a duplicate |
| mid-run `add` | an agent adds items during its run; keys are prefixed with its item key |
| `CLAIM` record | a lease with expiry on an item; `start` becomes one claimer among several |
| cross-task `after` | an item waits for an item of another task |
| worktree isolation | more than one writing item at a time |

**Possible blockers in this design.** The first three need care during the work-item build; the
rest can wait.

| # | Issue | Blocks | What to do |
|---|---|---|---|
| 1 | `running` is not board state. It comes from `active_runs` with `pid_alive`, which only works on the scheduler's machine. | independent workers | Now: `ready` and `idle` take the set of running keys as an argument and read nothing else outside the board. Later a `CLAIM` lease supplies that set. |
| 2 | `close` is only defined for an idle task. With several expanders, one can close while other items run. | coordinated swarm | Now: decide the rule. Suggested: a `close` while other items are running or ready is invalid, except from a `close_only` item, which drops the rest. |
| 3 | Keys have no reserved separator for a task. | cross-task `after` | Now: `add` rejects `:` in keys, so `task:key` stays free. |
| 4 | "Agents never call `add`": output is only accepted in the final REPORT. | mid-run publishing | Later: relax the rule. `add` already validates and prefixes, so it is a new caller, not a new path. |
| 5 | The supervisor fires only on idle; nothing reacts to a single record. | event-driven work | Later: triggers. They call `add` and need no change here. |
| 6 | The writer gate allows one writing item per task, and the tree is shared by every task in the same directory. | parallel writers | Later: worktree isolation, then the gate counts per worktree. |
| 7 | One `SchedulerLock` per BLAST_HOME; appends are serialised with `flock` on the board file. Safe for many processes on one machine, not across machines. | independent workers on several machines | Later: the database case in *No job database*. |
| 8 | Every scan replays the task's board; a swarm writes far more records. | throughput | Later: the derived index in *No job database*. |
| 9 | Item limits and `approve` are per task. A swarm can hit the limit quickly, and `approve: all` makes a person the bottleneck. | throughput | Later: tune limits; prefer `approve: writes`. |

Rules that keep the swarm possible while building work items:

- `ready`, `idle`, `why_idle` and the gates read only their arguments. Process state (`Slots`,
  PID checks) stays in the scheduler.
- `add` is the only way to create items, whoever calls it.
- Runs are keyed by item key, so a claim can attach to an item later without a schema change.

## No job database

A SQL job queue would give indexed scans and transactional claims, but makes two sources of truth
that a crash can split. Claims and crash recovery are already covered: one `SchedulerLock` per
BLAST_HOME, `Slots` leases, board revalidation before launch, and `reconcile_runs`. Runs take
minutes, so the scan cost does not matter yet.

If scans get slow, add SQLite as a **derived index**: updated on append, rebuildable by replaying the
board, deletable at any time. A database as the source of truth is only worth it for several
schedulers across machines.

## Deleted

- `flows/plan.py` (`run_plan`); the threads in `flows/combinators.py` (they become compile functions)
- `planner_due`, `_planner_reason`, `PlannerReason`, `StepRef`, `RunIntent`, `BlockIntent`, `Decision`
- stages, `next`, `escalate`, `PlanState.stage_index`, `plan_status` stage fields
- in `core/plans.py`: `plan_state`, `normalize_stages`, and the stage limits in `PlanLimits`
- `harness/plan_harness.py` (the uncommitted draft), folded into `ready`/`idle`/`why_idle`

## Build order

1. `ITEM`, `DROP`, `RETRY`, `HOLD`/`RELEASE` records; `add`, `drop`, item state, `ready`, `idle`,
   `why_idle` as pure functions over task state, with tests.
2. `deps_gate` and `writer_gate`; gates take `Item`; `retry_gate` counts attempts by item key.
3. Scheduler on `Item`: run key = item key, active check by key, `start`, `apply`; delete
   `BlockIntent`.
4. Supervisors `planned` and `fixed`; scanner calls `on_idle`.
5. Planner prompt and CLI: REPORT with `items` / `drop` / `close` replaces `blast plan --decision`;
   delete `PLAN`, stages, `run_plan`.
6. People: `human` items, HUMAN_REPLY with `reject`, the `approve` setting, CLI for drop, retry
   and hold; dashboard by item state.
7. Flows as compilers (`seq`, `par`, `retry`), replacing the combinator threads; then `fn` items
   for `when`/`switch`.

## Open questions

- Item limits per task (count, depth of `after` chains) to replace `max_stages` and
  `max_steps_per_stage`.
- Generator flows (`flows/driver.py`, `Scheduler.own`, `submit`, `launch`): they cannot compile to
  items and are lost on a crash. Delete them with `run_plan`, or keep them for short scripted runs.
- What a `close` does while other items are running or ready (see *Swarm*, blocker 2).
- Whether `approve` should also gate items added by a flow or a trigger.
- Whether a person's plain message should wake the supervisor instead of waiting for the next
  planner item.
- Whether `human` items need a timeout or reminder.
- Dashboard layout without stages: group by `group` label, or draw the `after` graph.
