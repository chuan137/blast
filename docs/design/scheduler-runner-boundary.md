# Scheduler, agent runner, and board responsibilities

## Contract

The target architecture has one scheduler per `BLAST_HOME` for managed agent runs.
This is a migration target, not a description of all current entry points.

### Current workflows and scope

- **Automatic dispatch:** the existing dispatcher scans eligible `auto` tasks and
  starts agent processes. Non-auto tasks are not picked up by default background
  scanning.
- **Interactive work:** a user starts an agent session from the CLI and works with it
  interactively. The agent may read or write board context on command. This is not a
  dispatch request from the board and does not require the scheduler to launch or own
  the interactive session.
- **Legacy direct-run entry points:** reviewer commands are an existing exception;
  role-specific `round` commands also exist in code. These are compatibility entry
  points, not a general board-driven manual-dispatch workflow.

There is currently no manual-dispatch action in the UI. A future feature could let a
user explicitly request an agent from the board through the UI or CLI. That would be
**manual dispatch** and should use the same unique scheduler as automatic dispatch,
but adding that feature is not required for this refactoring.

For managed runs, the scheduler owns policy and assignment:
it reads the current plan and board state, chooses one or more eligible steps (including
fan-out), enforces capacity, validates that an assignment is still current, and rejects
stale or duplicate requests. A step ID names a planned unit of work; the scheduler
chooses from the IDs already declared in the plan.

The agent runner (`agent_runner`) owns only process lifecycle for an accepted assignment.
Keep the module filename `blast/agents/runner.py`. When importing the module, use the
alias `agent_runner` to distinguish process execution from scheduling, for example
`from blast.agents import runner as agent_runner`, followed by
`agent_runner.run(...)`. The target execution API is `run()`; the current implementation
is still named `run_assignment()` until the code migration.

1. Build the child process context from the assignment and role configuration.
2. Start the process in its own process group and enforce its timeout.
3. Record process lifecycle events (`AGENT_STARTED` and `AGENT_FINISHED`).
4. Return process outcome and usage to the scheduler.

The agent runner does not select tasks or steps, validate scheduling policy, reserve capacity,
write `STEP_START`, or decide what work should be retried.

Run-record interpretation and task-board reads belong behind `BlastEngine`'s board API.
The agent runner may ask the engine for session-resumption data and run-window entries, but
does not parse `AGENT_STARTED` / `AGENT_FINISHED` records itself. In the assignment API,
process success is based on the process result; whether the assigned work met its goal
is a scheduler/domain decision. The temporary `run_round` adapter retains legacy
progress checks until it is removed.

## Run status: board first, notification second

`AGENT_STARTED` and `AGENT_FINISHED` are durable lifecycle facts and belong on the
project board. The agent runner writes them through the board API. The board's exclusive lock
serializes these writes with every other board write; the resulting log order is the
order in which writes committed, not a guarantee of assignment order or causal order.

The scheduler derives observable run status by pairing these records and checking the
recorded process/timeout state. A future callback, event, or wake-up hook may notify the
scheduler promptly after a write, but it is only a latency optimization: the board is
the source of truth, and periodic rescans must recover missed notifications.

`STEP_START` is different: it is an assignment/state-transition record, not a process
lifecycle record. The scheduler writes it when it accepts a planned-step assignment,
before asking the agent runner to launch the process. This makes duplicate claims visible
and lets fan-out assign distinct planned steps concurrently.

## Failure boundaries

- If process creation fails before `AGENT_STARTED` is committed, no run started and
  there is no run pair to record.
- Once `AGENT_STARTED` is committed, the agent runner must write `AGENT_FINISHED` after
  normal exit, timeout, or managed shutdown.
- If the agent runner itself is killed before writing `AGENT_FINISHED`, readers may infer
  that the process is no longer active from PID/timeout data. The unmatched start
  remains an honest record of incomplete cleanup; a separate recovery/reconciliation
  policy can be added later if the scheduler needs explicit terminal records.
- Concurrent agents can write the same board. The board lock orders writes but does
  not make conflicting domain actions compatible; domain write validation remains
  responsible for rejecting invalid transitions.

## Migration order

### Progress

- **Agent runner API (in progress):** `RunAssignment` and `run_assignment()` exist in
  `blast/agents/runner.py`. The assignment API accepts selected work, starts and
  supervises the process, records `AGENT_STARTED` / `AGENT_FINISHED`, and bases its
  outcome on the process result. It does not choose work or write `STEP_START`.
- **Board API:** `BlastEngine.last_run_session()` and `run_entries()` provide the
  agent runner's session-resume and log-summary reads without making the agent runner parse run
  records. `run_made_progress()` exists only for the legacy adapter.
- **Compatibility remains:** `run_round()` still selects work via `open_work()`, uses
  legacy policy checks, writes `STEP_START` after spawning, and uses board progress to
  determine success. Existing dispatcher, agents CLI, reviewer CLI and tests still call
  this path. The system has not yet been switched to the single-scheduler contract.
- **Validation:** agent runner/dispatch/policy tests passed after adding `run_assignment()`
  and Board API methods. Re-run the focused and broader suites after each migration
  step; dashboard has four separately known stale UI assertions concerning missing
  `toggleParent` / `withPlanLink` / `planNext` names.

### Remaining migration

1. **Finish agent runner boundary:** keep `blast/agents/runner.py` and use the module
   import alias `agent_runner` where appropriate; no file rename is needed. Rename
   `run_assignment()` to `run()` and expose it as the only process-execution API,
   called as `agent_runner.run(...)`. Keep process-group management,
   timeout, subprocess result parsing, usage/cost
   collection, and `AGENT_STARTED` / `AGENT_FINISHED` writes here. Keep board reads
   behind `BlastEngine`.
2. **Build the unique scheduler:** route automatic dispatch through one scheduler per
   `BLAST_HOME`. It selects the board-defined step IDs, validates/reserves assignments,
   enforces capacity, writes `STEP_START` before launch, then passes an immutable
   assignment to `agent_runner.run()`. Board events may wake it; board replay remains
   authoritative. A general manual-dispatch UI/CLI is future scope, not a prerequisite.
3. **Switch managed-run callers:** migrate `Dispatcher` and reconcile the existing
   `blast.agents` and `blast.reviewer` CLI/watch entry points with that scheduler,
   rather than retaining independent work-selection paths. This does not route
   user-started interactive sessions through the scheduler: their board reads/writes
   remain ordinary context operations. Any future board-driven manual dispatch must
   use the same scheduler instead of starting another one or invoking the agent runner
   directly.
4. **Remove transitional behavior and dependencies:** after no callers remain:
   - delete `run_round()` and remove its export from `blast/agents/__init__.py`;
   - remove `open_work`, `REVIEWER`, and `DEFAULT_MAX_ATTEMPTS` imports from
     `blast/agents/runner.py`;
   - remove `Alive` / `pid_alive` from agent runner imports and remove the legacy `alive`,
     `auto_only`, `reviewer_enabled`, `manager_enabled`, `expected_step`, and
     `reserved_steps` agent runner parameters;
   - remove agent-runner-side plan selection, candidate revalidation, and `STEP_START`
     writing; those belong to the scheduler;
   - remove `BlastEngine.run_made_progress()` if no consumer remains; process success
     must not be inferred from task progress;
   - move scheduling-only fields/policy (`max_attempts`, role concurrency limits and
     work eligibility) out of agent runner configuration if they are no longer needed to
     construct the process;
   - update role/reviewer entry points, tests, docs and exports to use scheduler
     assignments rather than `run_round()`.

The temporary `run_round()` compatibility adapter is a second work-selection path,
not part of the target design; remove it rather than retaining it as a hidden fallback.
