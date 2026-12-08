# Agent calls and flows

**[PARTIAL]**（调用与流程已实现，生成器流程尚无崩溃回放。）

代码依据：[blast/harness/calls.py](../../blast/harness/calls.py) · [blast/flows/driver.py](../../blast/flows/driver.py)。

Implementation: `blast/harness/calls.py`, `blast/harness/admit.py`, `blast/harness/scheduler.py`
(`submit` and `own`), `blast/harness/flowspec.py`, `blast/flows/`. Tests: `tests/test_calls.py`,
`tests/test_flow_steps.py`, `tests/test_admit.py`, `tests/test_flows.py`. The work-item model these build on is
in [`work-items.md`](work-items.md).

## Goal

Program "call an agent, gather its effect" in a future style, and assemble multi-step processes (agent runs and
in-process harness steps) with plain conditions and switches.

## Terms

**[DONE]**

- **Effect** (`calls.py`): frozen dataclass of what a run did, read back from the board: `outcome`
  (ok|error|timeout|abandoned|dropped|deferred|denied|skipped), `run_id`, `entries` (messages in board order, potentially interleaved with other runs) between the run's `AGENT_STARTED`
  and `AGENT_FINISHED`, `cost_usd`, `data`, `reason`.
- **AgentCall** (`calls.py`): a `Future[Effect]` for one scheduled run, carrying `key` and `assignment`.
- **Step** (`blast/flows/steps.py`): `Callable[[Ctx], Future[Effect]]`. `agent`, `harness` and `wait` all have
  this type.
- **admit gates** (`admit.py`): `item_gates` checks dependencies, roles, retries, writer and session admission in order. The scheduler adds throttle and budget gates.

## Behaviour

**[DONE]**

- `Scheduler.submit(...)` returns an `AgentCall` and never `None`. A request that cannot start is an
  already-resolved call whose Effect is `deferred` (capacity, throttle or budget; try again later), `denied`
  (a guard refused) or `skipped` (nothing to run), with `effect.reason`. `scan()` goes through the same gates.
- Failed runs resolve to `Effect(outcome="error")`, never raise. `gather(calls)` returns effects in order and
  does not raise for run failures; `as_completed` yields them as they finish.
- `harness(fn)` runs `fn(ctx)` on a pool and returns `Future[Effect]`. Its `record` parameter is retained for callers. The wrapper writes no event.
- `@flow` generators (`blast/flows/driver.py`): `yield step` resumes with the Effect, `yield [..]` gathers,
  `any_of` waits for the first; errors arrive via `gen.throw`. No replay: a flow that dies mid-way is lost.
- Flows own their work: `Scheduler.own()` is an in-memory marker (one scheduler per `BLAST_HOME` owns
  scanning), so a flow and the scan loop never both dispatch the same item.
- Combinators `seq`, `par`, `when`, `switch`, `retry` (`blast/harness/flowspec.py`, re-exported by
  `blast/flows/combinators.py`) are compiled flows: values that compile to work items, not Steps. The
  `blast/flows/__init__.py` docstring describes the two flavours.

## Decisions

**[DONE]**

1. Threads and `concurrent.futures`, not asyncio (the runner blocks on subprocess and the board lock).
2. Explicit `submit` goes through the admit gates, not around them.
3. Failure is an `Effect`, not an exception.

## Crash recovery

**[PARTIAL]**（流程崩溃后缺少回放机制。）

Generator flows live in memory. Restoring their instruction pointer and pending calls after a crash is a future extension. Durable work uses board items.
