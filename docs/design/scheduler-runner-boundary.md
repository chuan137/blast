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
`agent_runner.run(...)`. The assignment-based execution API is `run()`.

1. Build the child process context from the assignment and role configuration.
2. Start the process in its own process group and enforce its timeout.
3. Record process lifecycle events (`AGENT_STARTED` and `AGENT_FINISHED`).
4. Return process outcome and usage to the scheduler.

The agent runner does not select tasks or steps, validate scheduling policy, reserve capacity,
write `STEP_START`, or decide what work should be retried.

Run-record interpretation and task-board reads belong behind `BlastEngine`'s board API.
The assignment API may ask the engine for session-resumption data, but does not parse
`AGENT_STARTED` / `AGENT_FINISHED` records itself or inspect task contributions.
Process success requires a zero exit status and a structured result without an error;
whether the assigned work met its goal is a scheduler/domain decision.
The assignment API does not return a `wrote` field or attribute entries in its run
window to the child. The temporary `run_round` adapter retains legacy progress checks
and interval readback until it is removed. An interval is not attribution.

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
- Launch and the start-record commit remain under the board write lock, so child
  board writes cannot precede `AGENT_STARTED`. Session lookup uses the already locked
  snapshot rather than taking another board lock. If the commit fails after launch,
  the runner terminates the process group, reaps the leader, closes pipes, and
  propagates the error.
- Once `AGENT_STARTED` is committed, the agent runner must write `AGENT_FINISHED` after
  normal exit, timeout, or managed shutdown.
- Waiting exceptions also terminate/reap the process group and record an error
  `AGENT_FINISHED` with subtype `wait_failed` before propagating the exception.
  Failures to persist a lifecycle record remain explicit errors, not successful runs.
- If the agent runner itself is killed before writing `AGENT_FINISHED`, readers may infer
  that the process is no longer active from PID/timeout data. The unmatched start
  remains an honest record of incomplete cleanup; a separate recovery/reconciliation
  policy can be added later if the scheduler needs explicit terminal records.
- Concurrent agents can write the same board. The board lock orders writes but does
  not make conflicting domain actions compatible; domain write validation remains
  responsible for rejecting invalid transitions.

## Migration order

### Progress

- **Assignment API completed for this phase:** `RunAssignment` and `run()` exist in
  `blast/agents/runner.py`. The assignment API accepts selected work, starts and
  supervises the process, records `AGENT_STARTED` / `AGENT_FINISHED`, and bases its
  outcome on exit status and structured output, independently of board progress.
  It does not choose work, write `STEP_START`, or read back task contributions.
  Process spawning, waiting, group cleanup and outcome recording are shared with
  the legacy adapter rather than duplicated. Live tracking uses the unique start
  entry ID, including concurrent assignments on the same task and role.
- **Board API:** `BlastEngine.last_run_session()` and `run_entries()` provide the
  session-resume and legacy interval reads without making the agent runner parse run
  records. `run_entries()` and `run_made_progress()` are used only by the legacy
  adapter, not the assignment API.
- **Automatic scheduler migration completed:** `Dispatcher` now owns work selection,
  capacity, fresh-board revalidation, in-memory reservations and `STEP_START` for planned
  assignments, then calls `agent_runner.run()` with a frozen `RunAssignment`. It holds a
  non-blocking OS advisory lock on a canonicalized `BLAST_HOME` for its lifetime; the
  kernel releases that lock if the owning process exits unexpectedly. Completion wakes
  the dispatcher, and periodic durable-board rescans recover missed notifications and
  make retry/continuation decisions from current state.
- **Compatibility remains:** `run_round()` still selects work and serves direct agent
  and reviewer CLI calls. Those direct-run entry points are intentionally not migrated
  in this phase; the service's automatic dispatcher (including reviewer watch mode)
  uses the scheduler assignment path.
- **Validation:** direct assignment tests cover exit status/structured output, absence
  of policy and contribution reads, session reuse/rotation, usage/model collection,
  spawn and start-commit failures, waiting exceptions, start-before-child-write
  ordering, normal-exit stragglers, timeout, shutdown (including before live
  registration), and concurrent tracking. The focused command is
  `.venv/bin/pytest tests/test_runs.py tests/test_roles.py tests/test_dispatch.py tests/test_plan_policy.py tests/test_projects.py`.
  Scheduler tests cover single-owner coordination, immutable assignment delivery,
  STEP_START-before-launch ordering, stale selection rejection, launch-failure
  reservation release, role capacity, parallel plan steps, and periodic rescanning.
  The focused command passed 128 tests. The full suite passed 609 tests and retained
  the four known dashboard assertion failures below.
  Dashboard has four separately known stale UI assertions concerning missing
  `toggleParent` / `withPlanLink` / `planNext` names; passing the focused command does
  not mean the entire suite is green.

### Remaining migration

1. **Preserve the completed runner boundary:** keep `blast/agents/runner.py` and call
   the assignment API as `agent_runner.run(...)`; no file rename is needed.
   Keep process-group management, timeout, subprocess result parsing, usage/cost
   collection, and `AGENT_STARTED` / `AGENT_FINISHED` writes here. Keep session reads
   behind `BlastEngine`, and preserve launch/start-record ordering under the board
   lock. The legacy adapter remains a compatibility entry point, not a second
   target execution API.
2. **Unique automatic scheduler completed:** `Dispatcher` is the sole automatic
   work-selection path and enforces one owner per canonical `BLAST_HOME`. It validates
   planned assignments against a fresh replay, reserves them, writes `STEP_START`
   before launch, and calls `agent_runner.run()`. Board notifications are optimizations;
   periodic replays recover missed wake-ups.
3. **Remaining direct-run callers:** direct `blast.agents` and `blast.reviewer` CLI
   commands still use `run_round()` as a compatibility path. They are outside this
   phase and must be reconciled before removing the adapter. User-started interactive
   sessions remain ordinary board-context operations and are not scheduler-owned. Any
   future board-driven manual dispatch must use the same unique scheduler.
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
   - remove the shared lifecycle helper's `legacy_progress` switch, legacy `wrote`
     result/log formatting, and `_brief()` interval summary helper; the assignment
     API already omits this readback;
   - move scheduling-only fields/policy (`max_attempts`, role concurrency limits and
     work eligibility) out of agent runner configuration if they are no longer needed to
     construct the process;
   - update role/reviewer entry points, tests, docs and exports to use scheduler
     assignments rather than `run_round()`.

The temporary `run_round()` compatibility adapter is a second work-selection path,
not part of the target design; remove it rather than retaining it as a hidden fallback.
