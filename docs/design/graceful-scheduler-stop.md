# Grace period on scheduler stop, instead of immediate SIGKILL

## Problem (measured, t87)
`Scheduler.stop()` (`blast/harness/scheduler.py:1157-1169`) sets `live.abandoning`, then calls
`live.kill_all(signal.SIGKILL)` immediately — every live agent run's process group is killed on
the spot, with no chance to finish. `LiveRuns` (`blast/agents/runner.py:126-184`) is documented
as "processes started by this runner and not yet reaped, so a server can kill them on shutdown"
(`runner.py:127`) — kill-on-shutdown is today's deliberate, documented design, not a bug.

In practice this fires on every dev-mode restart (a `watchfiles`-wrapped `blast-server` restarts
on any tracked file change) and on the crash-triggered auto-restart seen in t87. On t87, three
separate `review-3` attempts were SIGKILLed 34-45 seconds after starting, each recorded as
`AGENT_FINISHED outcome=abandoned` with real token cost (cache writes, partial output) and no
usable report — the review had to restart from scratch each time. See `t87` records
`t87#117/121/125` (abandoned) vs `t87#130` (ok, only once restarts stopped).

## Goal
Give `Scheduler.stop()` a grace period: wait for live runs to finish naturally (report, block, or
exit) for up to a configurable window before falling back to SIGKILL, instead of killing on the
spot. This protects against any restart trigger (file-watcher reload, Ctrl-C, deploy), not just
`watchfiles` specifically — the file-watcher wrapper itself has no debounce/batch flag to fix this
from the other side (checked: `watchfiles --help` offers `--sigint-timeout` / `--grace-period` /
`--sigkill-timeout` only for how a *target command* is killed, not for delaying the restart
decision itself).

## Shape of the fix
- Add a grace-period parameter to `Scheduler.stop()` (default should preserve today's
  roughly-immediate behavior for callers that pass nothing extra, since production shutdown
  still needs a bound — this is about giving a *short* in-flight run a chance to land, not
  about blocking shutdown indefinitely).
- During the grace period: do not SIGKILL yet; let runs already in progress continue, poll for
  completion.
- After the grace period elapses: SIGKILL whatever is still live, exactly as today.
- `live.abandoning` should probably still be set immediately (so no *new* run starts once a
  stop has been requested), only the kill itself is delayed.
- Decide and document: is the grace period a fixed constant, a `Scheduler.stop(timeout=...)`
  argument, or an env var the dev-mode wrapper sets differently from a production shutdown?
  Recommend starting with a `stop()` parameter (simplest, explicit at the call site) rather
  than new global config.

## Constraints
- Must not change `stop()`'s behavior for runs that are already finished or not live — only
  in-flight runs get the grace window.
- Must not hang indefinitely: a run that neither finishes nor can be interrupted within the
  grace period still gets SIGKILLed, same as today, just after the window instead of instantly.
- `outcome=abandoned` should remain reserved for runs actually killed during shutdown; a run
  that finishes naturally inside the grace period must record its real outcome (`ok`/`error`/
  `blocked`), not `abandoned`.
- Existing callers of `Scheduler.stop()` that rely on today's prompt-kill behavior (e.g. tests)
  should keep working without passing a new argument, or be updated deliberately if the
  default changes.
