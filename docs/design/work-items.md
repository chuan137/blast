# Work items

Status: built on branch `work-items` (tasks T1 to T9 of the implementation plan). It replaced the
plan/stage/planner machinery in `blast/core/plans.py`, `blast/harness/decision.py`,
`blast/harness/plan_harness.py` and `blast/flows/plan.py`, all deleted. Not yet run with real
agents. Where the code differs from this text, see *As built* at the end.
Implementation plan: [work-items-implementation.md](work-items-implementation.md). Follow-up:
[nested-work-items.md](nested-work-items.md).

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
  task handler or a person adds.
- **People use the same records.** Approval is a record on the item, rejection is a block. There
  is no separate human channel for the harness to interpret.

## Terms

- **item**: one unit of work on a task. Fields: `key` (unique within the task), `title` (one line
  for people), `role`, `model`, `after` (keys it waits for), `max_attempts`, `final`, `approve`
  (it needs a person's approval before it starts; set by the harness, see *People*),
  `payload` (role-specific, opaque to the harness). Stored as an `ITEM` message. Whether an item
  writes the working tree comes from its role, not from the item.
- **item state**, derived from the board. The first matching row wins:

  | state | meaning |
  |---|---|
  | `done` | has a REPORT, or (a `human` item) an accepting HUMAN_REPLY |
  | `dropped` | named in a DROP |
  | `blocked` | has a BLOCKED with no RETRY after it |
  | `running` | has an active run |
  | `waiting` (asked) | its latest ASK has no accepting HUMAN_REPLY or RETRY after it: a person has to answer |
  | `ready` | every `after` key done, role is not `human`, approved if `approve` is set, task not held |
  | `waiting` | anything else: on dependencies or on a person |

- **waiting on a person**: a waiting item whose `after` keys are all done and which is a `human`
  item or an unapproved `approve` item. An item whose dependencies are not done waits on them, not
  on a person, whatever its role.
- **over budget**: the task's run cost has reached its `max_cost_usd`. Read from the board. An
  over-budget task has no ready items except `final` ones.
- **idle**: a task with no running items, no ready items, no items waiting on a person, and not
  held.
- **task handler**: per-task-kind harness code that decides how a task starts, continues and ends.
  The harness calls it only when the task goes idle. It either adds a director item or closes the
  task itself.
- **director**: an item that decides what the task does next. Its REPORT may carry `items`, `drop`,
  `retry` or `close`; no other item's may. Only the task handler adds a director item, and only when the
  task is idle, so a task has at most one director at a time and nothing else runs beside it. A
  role is a director role when its `directs` property is set: `planner` directs a `planned` task,
  `decider` will direct a `deliberation` task.

## Board records

| Action | Kind | Fields | Written by |
|---|---|---|---|
| `ITEM` | msg | key, title, role, model, after, max_attempts, final, approve, payload, group (display only) | `harness.add` |
| `REPORT` | msg | item key, summary, optional `items`, `drop`, `retry` and `close` (director only) | the run, through the harness |
| `BLOCKED` | msg | item key, reason | a denying gate, the run (`blast bb report --blocked`), or a rejecting HUMAN_REPLY |
| `ASK` | msg | item key, question | the run (`blast bb report --ask`); the item waits on a person, not blocked |
| `HUMAN_REPLY` | msg | item key, text, `reject` (default false) | a person; settles a `human` item, answers an item's ASK, or rejects an item waiting for approval or an answer |
| `APPROVE` | msg | item key | a person; approves an `approve` item |
| `DROP` | msg | item keys, reason | a person, or the harness for a director's `drop` |
| `RETRY` | msg | item key, `prompt` (optional) | a person, or the harness for a director's `retry` |
| `HOLD` / `RELEASE` | msg | reason | a person |
| `RESOLVE_TASK` | msg | status, summary, learnings | `harness.apply(Close)` |

Every msg also has `author` and `summary` (`REQUIRED_FIELDS` in `core/common.py`). The writer fills
`summary` from the record's own text, so nobody writes it twice: `title` for ITEM, `reason` for
BLOCKED, DROP and HOLD/RELEASE, `text` for HUMAN_REPLY, `retry <key>` for RETRY and
`approve <key>` for APPROVE.

The table lists only the records of work items. The deliberation messages (`PROPOSE`,
`SPIKE_RESULT`, `CRITIQUE`, `DECIDER_CHECK`, `CHECKPOINT`, `COMPACT_SUMMARY`) are unchanged. Moving
topics onto items is a follow-up: a `deliberation` task kind whose turns are items and whose decider
is its director, so that PROPOSE, SPIKE_RESULT, CRITIQUE and DECIDER_CHECK become REPORTs with a
`contribution` field. CHECKPOINT and COMPACT_SUMMARY stay separate: they summarise the whole task,
and the engine reads context from the latest one.

`AGENT_STARTED` and `AGENT_FINISHED` stay and carry the item key. `STEP_START` is removed with no
replacement: it was written in the same append as `AGENT_STARTED` and only existed to carry the
stage index.

Removed: `PLAN` (and its decisions `plan`, `next`, `escalate`, `ask`, `done`, `give_up`),
`STEP_START`, stages, `stage_index`. No migration: there are no production boards.

A task gets `kind` (default `planned`) and `approve` (default `none`), set at declare time. `kind`
selects the task handler; `approve` is described under *People*. On the `TASK_CREATED` record the
field is `task_kind`, because `kind` is the record's own kind (`msg` / `event`).

Field names: REPORT, BLOCKED, HUMAN_REPLY, APPROVE and RETRY carry the item key as `item`; DROP
carries `keys`. A director REPORT stores the emitted keys in `items` (the items themselves are the
ITEM records), plus `drop`, `retry` and `close`.

A RETRY written by `blast bb retry KEY --prompt TEXT` carries the note as `prompt`; a plain retry
has no such field. The note of the item's latest RETRY, when no BLOCKED of the item followed it, is
appended to the first prompt of its next attempt, after the payload and the reports it waits for,
under "Guidance from a person on this retry" (`retry_note` in `item_work`). `blast bb show` shows
it on the item.

## Harness API

```python
add(task, items) -> list[str]          # validate, one atomic append
start(task, item, running) -> Future[Effect]  # deps gate, then roles/retry/writer/throttle/budget
                                       # gates, reserve, launch; a refusal is an Effect
                                       # (deferred/denied/skipped); `running` is the set of running keys
apply(task, result)                    # task handler result: items -> add, Close -> RESOLVE_TASK
drop(task, keys, reason)               # DROP for the keys and every item that depends on them
```

`add` validates: known roles, a model the role allows, no `:` or `@` in keys, `after` keys exist
(on the board or in the batch) and are not dropped, no cycles, item limits per task, and no item
with a director role unless the call comes from `apply` (the task handler). An item identical to
one already on the board is skipped, so adding twice is safe. The same key with different content
is an error.

Item state, `ready`, `idle`, `why_idle` and the validation in `add` are pure functions in
`blast/core`. The writes (`add`, `drop`, the REPORT of a run) are engine methods that validate and
append under the board lock. The scheduler and the `blast bb` CLI call the same methods, so a
record written by an agent's CLI process is checked exactly like one written by the scheduler.

Worker output:

- A run ends its item with `blast bb report`. A REPORT says the item's success criterion was met.
- A run that cannot meet the criterion ends with `blast bb report --blocked --reason "..."`,
  which writes BLOCKED. This is a valid end of the run, not a failed attempt. The item's
  dependants stay waiting, and the director sees the block in `why.blocked` when the task goes
  idle. Without it, a negative result would be `done` and start its dependants at once.
- A run that a person's decision would unblock ends with `blast bb report --ask "..."`, which
  writes ASK (preferred over `--blocked` in that case). The item is `waiting` on a person
  (`bb ls`/`show` list it, the dashboard shows an answer box) and no attempt fails. When a person
  answers (`blast bb reply <task>/<key> --summary "..."` or the dashboard), the item is `ready`
  again; its next run resumes the same claude session (`--resume`) with the answer as its
  prompt, and does not count as a new attempt. If that session cannot be resumed, the run starts
  fresh and its first prompt carries the question and the answer. A RETRY drops a pending answer.
- A run that ends with neither is a failed attempt; the retry gate blocks the item when attempts
  run out.

Director output:

- The agent submits its REPORT through the CLI. The CLI validates `items`, `drop`, `retry` and
  `close` and returns the error to the agent, which corrects it in the same run.
- The engine writes the REPORT together with the new ITEMs, the DROP, the RETRYs or the
  RESOLVE_TASK in one append. Agents never call `add` themselves.
- Keys are flat: an item the director calls `review` is `review` on the board, so people and
  later rounds can name it. A key already on the board with different content is a validation
  error, and the director picks another key in the same run. Only director items carry a
  generated key (`planner@init`, then `planner@replan-2`, `planner@unblock-3`, `planner@wrapup-4`: why it was added, numbered after the first); `@` is reserved for them.
- A director REPORT must carry `items`, `retry` or `close`. A REPORT with none of them is invalid.
  `close` excludes `items` and `retry`, which would never run.
- `retry` may only name blocked items. `drop` may name any item that is not done.
- Blocked items do not outlive a director REPORT. In the same append the engine writes a RETRY
  for each key in `retry` and drops every other blocked item with its dependants. A retried item
  keeps its key and its dependants. What the director wants instead of a dropped item it adds
  under a new key. The engine reads only the board for this, not the item's payload or role.
- A director cannot emit another director item. The next director comes from the task handler
  when the director's items have finished and the task is idle again.
- A REPORT from a role that does not direct may not carry `items`, `drop`, `retry` or `close`.

Gate verdicts:

| gate | verdict | effect |
|---|---|---|
| `deps_gate` (item is not ready) | skip | nothing written |
| `roles_gate`, `retry_gate` | deny | BLOCKED with the reason |
| `writer_gate`, `throttle_gate`, scheduler `budget_gate` | defer | item stays ready, tried on a later scan |

The task budget is not a gate. It is part of `ready` (see *over budget*), so that an over-budget
task goes idle and its task handler can close it. The scheduler-wide cap (`budget_usd`) stays a
deferring gate and never makes a task idle.

## Control loop

The scanner is a reconciler: it observes the board and acts to move each task forward.

```python
for task in open_tasks():              # auto tasks in EXPLORING, as today
    running = running_keys(task)       # active runs and reserved slots
    stop_dropped(task, running)        # a running item named in a DROP is stopped
    if idle(task, running):
        harness.apply(task, task_handler(task).on_idle(task, why_idle(task)))
        task = reload(task)
    for item in ready(task, running):
        harness.start(task, item, running)   # adds item.key to running when it reserves
```

- Idle is checked first, so an item the task handler adds starts in the same scan.
- `running` is passed to `ready`, `idle` and the gates, and `start` adds to it. The second of two
  ready writing items therefore sees the first as running and `writer_gate` defers it, although
  the first run has not written `AGENT_STARTED` yet.
- `start` puts the item's payload and the REPORTs of its `after` items in the run's first prompt,
  and sets `BLAST_ITEM`. The Stop hook is one rule for every role: the run may stop when
  `$BLAST_ITEM` has a REPORT or a BLOCKED.
- When a run ends, the scheduler rescans that task. Nothing registers back: the board is the
  registry. The periodic scan picks up records written by other processes (a person's CLI, an
  agent writing through the CLI).
- The loop checks state on every scan; it keeps no memory of earlier firings. It cannot fire the
  task handler twice for one idle period, because every `on_idle` result takes the task out of idle
  (see *Task handler*). The task becomes idle again only through a new record. One scheduler
  process runs the scan, so `apply` has written before the next check.
- A ready item is always passed to `start`; the scanner never filters it out. An item whose role
  has no subscribed agent is denied by `roles_gate` (BLOCKED), so it cannot sit ready forever.
- A new task has no items, so it is idle with `why = start` and the task handler starts it on the
  first scan. To have a person start a task instead, leave it untagged (only auto tasks are
  scanned) or declare it held and RELEASE it.
- Dependencies are one pure function, `ready(task, running)`. The scanner uses it to find candidates;
  `start` checks it again as the first gate (`deps_gate`), because `start` has other callers and the
  board may have changed since the scan.
- An item whose dependency is blocked stays waiting until the task is idle; the task handler then
  sees the block in `why.blocked`. The task handler does not fire while other branches are running.
- A failed run writes no REPORT, so its item is ready again and is retried until `retry_gate`
  denies it. Attempts are counted per item key since its last RETRY; billing errors do not count.

## Task handler

```python
class TaskHandler(Protocol):
    def on_idle(self, task: Task, why: Why) -> Sequence[Item] | Close: ...

def task_handler(task) -> TaskHandler:
    return TASK_HANDLERS[task.get("kind", "planned")]
```

`on_idle` must move the task. It returns `Close`, or a batch of items in which:

- `after` names only items of the same batch, never items already on the board;
- so at least one item has no dependencies, and that root is ready or waits on a person.

Either way the task is no longer idle once `apply` has written the result: a ready root starts
(or is deferred and stays ready), a `human` item waits for a person, and a denied root writes
BLOCKED, which makes the task idle again with a new `why`. `apply` rejects a result that breaks
these rules as a task handler error. There is no "do nothing" result.

`why_idle(task)` returns `Why(kind, blocked, basis_id)`. The first matching row wins. `blocked`
lists the blocked items with their reasons for every kind, not only for `stuck`:

| kind | situation |
|---|---|
| `over_budget` | the task is over budget |
| `stuck` | some item is blocked |
| `drained` | every item is done or dropped |
| `start` | the task has no items |

The rows cover every idle task. An item left waiting on an idle task waits on a dependency, and
that dependency is blocked (`stuck`) or held back by the budget (`over_budget`): `add` refuses a
dropped `after` key and `drop` takes dependants with it, so nothing can wait on a dropped item.

`basis_id` is the task's last board entry id. Task handlers put it in the keys of the items they
add: a firing replayed for the same basis (`why.basis_id`, kept in the item's payload) returns the item already added, a duplicate that `add` skips.

Task handlers are pure: they read their arguments and return a value. If one raises, or returns a
result `apply` rejects, the harness writes a HARNESS_STEP error and skips the task until another
record is appended after that error.

The task handler is the only source of director items (see *director*). This keeps one place that
decides when a task is directed, puts at most one director on a task at a time, and means a
director's `close` never races other running items.

Built in:

- **`planned`** adds one planner item (its director) with `why` in its payload.
  - On `over_budget` the item is `final`: it is exempt from the task budget and its REPORT
    must be `close`.
  - On `stuck` the item's payload carries `why.blocked`, so the planner can retry or replace the
    blocked items (see *Director output*). The handler does nothing else for this kind.
  - It closes the task instead of adding a planner when `why.blocked` contains a planner item,
    whatever the kind, or when the task has reached its limit of planner items: BUDGET_LIMITED
    when over budget, else ABANDONED. This is what ends a planner that keeps failing, including a
    `final` one.
- **`fixed`** has no director. It runs a flow (see *Flows*): on idle it returns the flow's next
  items, and when the flow has none left it closes the task: RESOLVED when drained, ABANDONED when
  stuck, BUDGET_LIMITED when over budget.

## People

A person watches the board and acts on it with the same records the harness uses.

| A person wants to | Record | Effect |
|---|---|---|
| answer | `HUMAN_REPLY` on a `human` item | the item is done; its dependants become ready |
| approve | `APPROVE` on an item waiting for approval | the item is ready |
| reject | `HUMAN_REPLY` with `reject`, on a `human` item or an item waiting for approval | the harness writes BLOCKED with the reply as reason; the task goes stuck when idle |
| add work | `ITEM` through `add` | runs through `start` and the gates like any item; director roles are refused |
| cancel work | `DROP` | the items and their dependants are dropped; a running item is stopped |
| try a blocked item again | `RETRY` | the block is cleared and the attempt count restarts |
| pause a task | `HOLD`, then `RELEASE` | nothing new starts and the task handler does not fire; running items finish |

- A HUMAN_REPLY or APPROVE without an item key goes to the task's only item waiting on a person.
  With several waiting, the CLI asks which one.
- `human` items are never started: `ready` excludes them. They wait until a person replies. Once
  their `after` keys are done they keep the task from going idle; before that they do not, so a
  blocked dependency still reaches the task handler.
- A plain message from a person does not interrupt running work. The next planner item reads it.
  To change course at once, hold the task and drop or add items. To ask for a new plan, drop the
  pending items: the task goes idle and the task handler adds a planner.

**Approval.** A task's `approve` setting makes agents semi-automatic:

| `approve` | effect |
|---|---|
| `none` | director output runs as soon as it is ready |
| `writes` | items with a writing role wait for approval |
| `all` | every item a director emits waits for approval |

The engine applies it when it writes a director's REPORT: it sets `approve` on each gated item.
The planner cannot skip it, because the planner does not write the items. Items a person adds are
not gated.

- A gated item waits for its `after` keys like any item. When they are done it waits on a person,
  who then decides with the upstream reports in hand.
- Approval is per item: a person can approve one item of a batch and reject another.
- While a gated item's dependencies are not done it does not keep the task from going idle, so a
  blocked dependency reaches the planner without a person answering first.
- `human` stays the role for questions and tasks a person does. Approval is not an item.

**Reading the board.** Every item has a `title` written for people; keys are for the harness. The
dashboard shows item state from the table in *Terms*, and lists what waits for a person first.

## The planner as items

| Before | After |
|---|---|
| no plan yet: `plan` | `start`: the task handler adds a planner item |
| `stage_done` | `drained`: the task handler adds a planner item |
| `failed` | `stuck`: the task handler adds a planner item with the blocked list |
| `over_budget` | `over_budget`: a `final` planner item |
| decision `plan` with stages | REPORT with `items`; a stage becomes items with shared `after` |
| decision `next` | gone: dependencies replace stages |
| decision `ask` | REPORT with items `[human q]`; HUMAN_REPLY settles `q`, the task goes idle, and the task handler adds the next planner |
| decision `done` / `give_up` | REPORT with `close` |
| decision `escalate` (manager) | gone |
| planner priority over steps | gone: the planner only runs when nothing else can |
| `max_plans` | a limit on planner items per task |
| `max_writes_per_stage = 1` | writer gate: at most one running item with a writing role per task |
| `planner_due` (hooks, CLI hints) | the running planner item's `why` payload |

## Flows

Flows are an authoring layer above `add`. The scanner never sees them.

- `seq`, `par` and `retry` compile to items when the flow is added: `seq(a, par(b, c), d)` gives
  `a`, then `b` and `c` after `a`, then `d` after `b, c`; `retry(x, n)` sets `max_attempts`.
- Keys come from the flow's structure (`review/par.1/b`), so adding the same flow again is a no-op.
  A key is the path from the root joined with `/`: `seq.<i>` / `par.<i>` per nested container,
  `when.<i>.then` / `when.<i>.else` and `switch.<i>.<label>` per branch, then the leaf's own key.
  The root container and `retry` add no segment: `seq(a, par(b, c), d)` gives `a`, `par.1/b`,
  `par.1/c`, `d`.
- A flow is registered under a name; modules listed in `$BLAST_FLOWS` are imported by the server
  and the CLI so both see the same registry.
- `when` and `switch` are decided by the `fixed` task handler, not by an item. A `fixed` task names
  a registered flow at declare time (`flow`). On idle the task handler walks the flow: the parts
  already on the board are behind it; at the next `when` or `switch` it evaluates the condition on
  the reports and returns the chosen branch's items, up to the next branch point. The board stores
  the flow's registered name, so it must be importable and stable across restarts.
- So `seq(a, when(p, b, c), d)` runs `a`, goes idle, the task handler picks `b` or `c` and adds it
  with `d` after it. Each branch point is one idle.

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
| 2 | A `close` while other items run. | — | Resolved: only the task handler adds a director, only on idle, so nothing else runs when a director closes. |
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
- Only the task handler adds director items.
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
- `STEP_START`, `attempts_since_progress`, `BLAST_STEP` (replaced by `BLAST_ITEM`)
- stages, `next`, `escalate`, `PlanState.stage_index`, `plan_status` stage fields
- in `core/plans.py`: `plan_state`, `normalize_stages`, and the stage limits in `PlanLimits`
- `harness/plan_harness.py` (the uncommitted draft), folded into `ready`/`idle`/`why_idle`

## Build order

Tasks and steps are in [work-items-implementation.md](work-items-implementation.md). In short:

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

- Item limits per task (count, depth of `after` chains) to replace `max_stages` and
  `max_steps_per_stage`.
- Generator flows (`flows/driver.py`, `Scheduler.own`, `submit`, `launch`): they cannot compile to
  items and are lost on a crash. Delete them with `run_plan`, or keep them for short scripted runs.
- Whether `approve` should also gate items added by a flow or a trigger.
- Whether a person's plain message should wake the task handler instead of waiting for the next
  planner item.
- Whether `human` items need a timeout or reminder.
- Deliberation as a task kind (see *Board records*): when, and whether the reviewer hook and
  `record_turn`'s turn order then go away.
- Dashboard layout without stages: group by `group` label, or draw the `after` graph.

## As built

Differences between this document and the code on branch `work-items`:

| Topic | In the code |
|---|---|
| `start(task, item, running)` | `Scheduler.start_item`; `start()` already starts the scheduler thread. |
| Task `kind` on the record | `task_kind` on `TASK_CREATED`; `kind` on the task state. A `fixed` task also stores `flow`. |
| Run outcome for a dropped item | A new outcome `dropped` on `AGENT_FINISHED`. |
| `--items` | Takes inline JSON as well as a file or `-`: the planner cannot write files. |
| Fields a director may set | `key`, `title`, `role`, `model`, `after`, `max_attempts`, `payload`, `group`. Not `final` or `approve`. |
| Exit codes of `blast bb` writes | 3 when a rule refuses the write (nothing is written), 2 for bad input. |
| Ad hoc runs | `submit(role)` without an item runs the role once on the task, under key `adhoc:<role>`. It is how a task driven by hand gets a turn. |
| `blast bb reply` | Only answers a `human` item. The old path for a planner's `ask` went with `PLAN`. |
| Handler result that adds nothing | A task handler error, so an idle task cannot fire its handler on every scan. |
| `fixed` task that is stuck | Closes ABANDONED even when the flow has items left. A person who wants to retry must hold the task first. |
| `approve` and `fixed` tasks | Not applied: only a director REPORT sets `approve`. Still the open question below. |
| Flow types and registry | `blast/harness/flowspec.py`, re-exported from `blast.flows`; the `fixed` handler cannot import `blast.flows` without a cycle. |
| Generator flows | Kept as they were (`flows/driver.py`, `Scheduler.own`). Still the open question below. |
| Role table | `blast/agents/traits.py`, shared by the scheduler and the CLI. A role a server subscribes beyond the built-in ones is not visible to the CLI. |
| Names that still say "step" | `DEFAULT_STEP_ROLES`, `StepRole`, and the prompt files `step_task.md`, `explorer/step.md`, `reviewer/review_step.md`. Not renamed. |

