# Agent calls and flows

Status: implemented (steps 1-5). Code: `blast/harness/calls.py`, `blast/harness/admit.py`,
`blast/harness/scheduler.py` (`submit`, `own`), `blast/flows/`. Tests: `tests/test_calls.py`,
`tests/test_flow_steps.py`, `tests/test_admit.py`, `tests/test_flows.py`.

As built, differences from the plan: `Scheduler.launch(project, task, intent)` runs one exact intent from `decision_for` (flow step `run`), with the same board revalidation, gates and capacity as `scan` but no selection; `run_plan` is stateless between rounds and built on it; `decide()` is kept as `next_steps()` + the roles/retry gates (so its
tests are unchanged); throttle and the new scheduler `budget_usd` cap are gates the scheduler applies
before starting a run; `agent()` steps still run only what policy would, so a flow on a non-auto task
gets `skipped` effects; `submit` never returns `None`: a request that cannot start is an already-resolved
call whose Effect is `deferred` (not now: capacity, throttle, budget), `denied` (a guard refused; the plan
step is blocked) or `skipped` (nothing to run), with `effect.reason`; flow ownership is an in-memory `Scheduler.own()` (one scheduler per
BLAST_HOME owns scanning).

## Goal

Program "call an agent, gather its effect" in a future style, and assemble
multi-step processes (agent runs and in-process harness steps) with plain
conditions and switches, without touching the policy-driven plan/step machinery.

## Today

`Scheduler.scan()` -> `_candidates()` (board snapshot -> `decision.decide()`) ->
`_try_launch` -> `_reserve` (Slots lease) -> revalidate -> worker thread ->
`runner.run()` -> `handler(out)` callback. The only future is the one
`run_once` creates and wires in as the handler. A run's real effect is its
board records (`AGENT_STARTED`, `AGENT_FINISHED`, entries the agent wrote);
the returned dict is only a prompt to rescan.

## Non-goals (this plan)

- Rewriting `scan()` or `decide()` as a flow.
- Replacing the plan/step machinery.
- Replay / durable generators. A flow that dies mid-way is lost.

## Terms

- **next_steps**: `decision.decide(board) -> intents` (what could run). Pure.
- **admit**: gates deciding whether an intent may run now: allowed roles,
  retry limits, slots, throttle, budget. Today these are spread over
  `DecisionConfig`, `Slots`, `Throttle`.
- **Effect**: what a run did, read back from the board.
- **AgentCall**: a `Future[Effect]` for one scheduled run.
- **Step**: `Callable[[Ctx], Future[Effect]]`; an agent step and a harness
  step have the same type.

## Steps

Each step is independently shippable and leaves the existing tests green.

### 1. `Effect`, `AgentCall`, `Scheduler.submit`

- `Effect`: frozen dataclass: `outcome` (ok|error|timeout|abandoned), `run_id`,
  `entries` (board entries between this run's `AGENT_STARTED` and
  `AGENT_FINISHED`), `cost_usd`, `data`. Built from the board, not from the
  runner's dict, so it can be rebuilt later.
- `AgentCall(Future[Effect])` carries `key` and `assignment`.
- Extract the body of `_launch_run` into `submit(project, task, role, *, cwd,
  model) -> AgentCall` (as built: never None; a refusal is a resolved call, see above). `_run_assignment`
  resolves the call instead of invoking `handler`; `subscribe(handler)` becomes
  `add_done_callback`.
- `scan()` calls `submit`; `run_once` becomes submit + `result()`.
- Failed runs resolve to `Effect(outcome="error")`, never raise.
- Done when: existing scheduler/runner tests pass unchanged; new tests cover
  submit's stale / no-capacity / ok / error paths.

### 2. `gather`, `as_completed`

Thin helpers over the futures. `gather(calls)` returns effects in order and
never raises for run failures. Done when: tests with fake runners cover order
and partial failure.

### 3. `harness` steps

`harness(fn)` runs `fn(ctx)` on a pool and returns `Future[Effect]`. Only
steps that act are recorded on the board (a `HARNESS_STEP` event); pure reads
are not, to keep the board quiet. Done when: a mixed agent + harness list can
be gathered.

### 4. Admit gates

Move the "may it run now" checks behind one `admit(intent, ctx) ->
allow | defer | deny` list: roles, retry limits (out of `decide()`), slots,
throttle, and a budget check. `defer` means try again later (as slots do now),
so exhausted budget pauses work rather than dropping it. `submit` goes through
the same gates as `scan()`. This changes what `decide()` returns, so its tests
need care; do it as its own commit.

### 5. Flow driver and combinators

- `@flow` generator driver: `yield step` resumes with the Effect, `yield [..]`
  is a gather, thrown errors arrive via `gen.throw`. No replay.
- Combinators over the same `Step` type: `seq`, `par`, `when`, `switch`,
  `retry`.
- Flows live in `blast/flows/` and depend on the scheduler, not the reverse.
- A flow-owned task carries a marker that `decide()` skips, so a flow and the
  scan loop never both dispatch the same step.
- `run_plan(plan)`: a generic flow for dynamic plans that re-reads the board at
  each stage boundary, so human edits to a running plan are still seen.

## Decisions to confirm

1. Threads and `concurrent.futures`, not asyncio (the runner blocks on
   subprocess and the board lock).
2. Explicit `submit` goes through policy admit, not around it.
3. Failure is an `Effect`, not an exception.
4. Flows alongside policy, not replacing it. Later option: `decide()` as one
   built-in flow, only once the driver has replay and the policy tests pass
   against it.
5. Is a plan editable by humans while it runs? If not, `run_plan` can keep the
   plan in a local variable.

## Risks

- Two dispatchers on one task: mitigated by the ownership marker (step 5).
- Board noise from harness records: only record acting steps.
- Step 4 changes `decide()`'s contract: separate commit, run policy tests first.
- Flows are lost on crash until replay exists: keep long-running work on the
  policy path.
