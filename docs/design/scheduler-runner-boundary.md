# Scheduler, agent runner, and board responsibilities

## Contract

There is one scheduler per `BLAST_HOME` for managed agent runs. The scheduler owns
selection and capacity; the policy derives business decisions from board state, and
the runner owns child-process lifecycle.

### Current workflows and scope

- **Automatic dispatch:** the service scans only `auto` plan tasks. `decision.decide(task,
  config)` returns immutable typed `RunIntent` and `BlockIntent` candidates; it does not
  inspect PIDs, reserve capacity, write board records, or launch agents. `planner_due()`
  is the business-only query used by planner Stop hooks and CLI hints, so an active
  planner run cannot mask work owed by that planner.
  Policy role configuration and process subscriptions are distinct. Continuous service
  defaults policy roles to its configured subscriptions; callers can pass `decision_roles`
  explicitly. A one-shot `round` evaluates against built-in roles plus the requested
  role, so it skips another available role instead of persisting a misleading `BLOCKED`.
  A role absent from policy configuration produces a `BlockIntent`; a configured role
  without a local subscription is simply not runnable by this process.
  `reconcile` marks unmatched runs abandoned when the process is gone or its timeout
  expires. The service then applies active-run exclusion, `Slots`, and round-robin
  project ordering. `Throttle` pauses after billing failures with exponential backoff
  (5 minutes to 1 hour), reset by a successful run.
- **Claiming:** `BlastEngine.claim_run()` revalidates the intent under the board's
  exclusive lock, starts the process through the runner's launch callback, and commits
  `STEP_START` plus `AGENT_STARTED` together. The launched process cannot write to the
  board before those records are durable. A rejected/stale intent launches nothing.
  Launch failures are still paired `AGENT_STARTED` / `AGENT_FINISHED` records, so retry
  budgets are bounded. Billing failures are explicitly marked and excluded from retry
  counts for both planner and steps.
- **Service lifecycle:** `scheduler.Scheduler` coordinates discovery, capacity, policy
  revalidation, scans and shutdown, including worker threads, runner completion callbacks
  and slot release. `scheduling.py` contains slots, throttle, fair ordering and the
  canonical-home ownership lock. Agent runtime reconciliation completes stale run
  records through the board API.
  `poke()` and run completion wake scans early; periodic scans recover missed events.
  One-shot and continuous requests share the same selection and claim path.
- **Other workflows:** CLI hints and Stop hooks use `planner_due`, not scheduling
  eligibility. Legacy interactive reviewer obligations live in the reviewer hook,
  outside auto-task policy. `core.plans` owns schema validation and event-derived plan
  state, not work selection.
- **Interactive work:** a user starts an agent session from the CLI and works with it
  interactively. The agent may read or write board context on command. This does not
  require the scheduler to launch or own the interactive session.
- **One-shot dispatch:** `blast agents round` and `blast reviewer round` request one
  scheduler-validated assignment. They share the unique scheduler, policy, capacity,
  freshness validation and atomic claim path with continuous auto scheduling. There is
  no equivalent manual-dispatch action in the UI.

For managed runs, policy describes what work is due; the scheduler chooses which due
intent can run now. Candidate intents are not written as a second queue. A step ID names
a planned unit of work; the scheduler chooses only IDs already declared in the plan.

The agent runner (`agent_runner`) owns process lifecycle for an accepted assignment.
Keep the module filename `blast/agents/runner.py`. When importing the module, use the
alias `agent_runner` to distinguish process execution from scheduling, for example
`from blast.agents import runner as agent_runner`, followed by
`agent_runner.run(...)`. The assignment-based execution API is `run()`.

1. Build the child process context from the assignment and role configuration.
2. Start the process in its own process group and enforce its timeout.
3. Use `BlastEngine.claim_run()` to atomically validate the intent, launch the child,
   and record the process lifecycle events.
4. Return process outcome and usage to the scheduler.

The agent runner does not select tasks or steps, reserve capacity, or decide what work
should be retried. It receives a validation callback from the service, which the board
claim invokes while holding the board lock.

Task-board reads and durable transitions belong to `BlastEngine`'s board API.
`core.runs` pairs persisted `AGENT_STARTED` / `AGENT_FINISHED` records.
The assignment API uses `agents.runs.last_session()` to select a resumable session
from the locked board snapshot; it does not inspect task contributions.
Process success requires a zero exit status and a structured result without an error;
whether the assigned work met its goal is a scheduler/domain decision.
The assignment API does not return a `wrote` field or attribute entries in its run
window to the child. Process success is independent of task progress; an interval is
not attribution.

## Run status: board first, notification second

`AGENT_STARTED` and `AGENT_FINISHED` are durable lifecycle facts. `BlastEngine.claim_run()`
holds the board's exclusive lock while it validates the intent, launches the child, and
commits the optional `STEP_START` together with `AGENT_STARTED`. A child blocked on the
board lock cannot publish work before its start record exists. Run completion is appended
by the runner through the board API.

The scheduler derives observable run status by pairing these records and checking the
recorded process/timeout state. `agents.runs.reconcile_runs(board, task)` writes an
`AGENT_FINISHED` with outcome `abandoned` for an unmatched run whose process exited or
whose timeout expired. This turns process recovery into an explicit, idempotent board
transition; periodic scans remain the source of recovery if notifications are missed.

`STEP_START` is an assignment/state-transition record, not a process lifecycle record.
For planned work it is committed in the same transaction as `AGENT_STARTED`; the board
log ordering therefore makes step claims visible without a separate queue or lease record.

## Failure boundaries

- A stale intent is rejected under the board lock before a process is started or any
  claim event is committed.
- A spawn failure still commits `STEP_START` (when applicable) and `AGENT_STARTED`,
  followed by `AGENT_FINISHED(error, spawn_failed)`. This consumes a normal retry and
  prevents an immediate hot loop. Billing failures carry an explicit marker and do not
  consume the retry budget.
- If the board commit fails after process creation, the runner terminates the process
  group, reaps the leader, closes pipes, and propagates the error.
- Once `AGENT_STARTED` is committed, the runner writes `AGENT_FINISHED` after normal
  exit, timeout, or managed shutdown. Waiting exceptions also terminate/reap and record
  an error finish with subtype `wait_failed` before propagating.
- If the runner is killed before writing a finish, the next reconciliation uses PID and
  timeout information to mark the run abandoned. Board writes remain ordered but do not
  make conflicting domain actions compatible; domain write validation rejects those.

## Module boundaries

- `harness/decision.py`: pure `decide(task, config) -> Decision` and `planner_due(task)` queries.
- `harness/admit.py` and `harness/runs.py`: admission gates and retry/progress policy.
- `harness/scheduling.py`: thread-safe in-memory `Slots`, billing `Throttle`, project-fair
  candidate ordering, and `SchedulerLock` for canonicalized `BLAST_HOME` ownership.
- `harness/scheduler.py`: `Scheduler` scans projects, obtains candidates, reserves capacity,
  atomically claims, manages worker threads and completion handlers, releases slots,
  wakes/rescans, and coordinates shutdown. Callers import `Scheduler` directly.
- `harness/calls.py` and `harness/hooks.py`: scheduled effects and Stop-hook obligations.
- `agents/runner.py`: context and process lifecycle for one claimed assignment; no policy or
  capacity selection.
- `agents/runs.py`: process liveness, timeout expiry, session selection, run summaries,
  and `reconcile_runs()` for completing abandoned run records through the board API.
- `core/runs.py`: pairing of persisted run records, without runtime inspection.
- `core/blackboard.py`: durable board transitions, including `claim_run`, `start_run`,
  and `finish_run`; no process inspection or session-resumption policy.

The harness depends on agents and core; agent runtime depends only on core.
`python -m blast.harness` owns the orchestration CLI; `python -m blast.agents`
remains a compatibility adapter, not a runtime dependency on harness policy.

The `blast agents round` and reviewer round entry points submit a one-shot request through
the same scheduler, policy and claim path as continuous scheduling. Non-auto turns remain
interactive. Any future board-driven manual dispatch must use this same unique scheduler.
