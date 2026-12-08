# Grace period on scheduler stop, instead of immediate SIGKILL

**[DONE]**

代码依据：[blast/harness/scheduler.py](../../blast/harness/scheduler.py) · [blast/server.py](../../blast/server.py)。

## Problem (measured, t87)
Before the grace window, scheduler shutdown killed all live process groups immediately.

Before the fix this fired on every dev-mode restart (a `watchfiles`-wrapped `blast-server` restarts
on any tracked file change) and on the crash-triggered auto-restart seen in t87. On t87, three
separate `review-3` attempts were SIGKILLed 34-45 seconds after starting, each recorded as
`AGENT_FINISHED outcome=abandoned` with real token cost (cache writes, partial output) and no
usable report — the review had to restart from scratch each time. See `t87` records
`t87#117/121/125` (abandoned) vs `t87#130` (ok, only once restarts stopped).

## Goal
`Scheduler.stop()` supports a grace period: wait for live runs to finish naturally (report, block, or
exit) for up to a configurable window before falling back to SIGKILL, instead of killing on the
spot. This protects against any restart trigger (file-watcher reload, Ctrl-C, deploy), not just
`watchfiles` specifically — the file-watcher wrapper itself has no debounce/batch flag to fix this
from the other side (checked: `watchfiles --help` offers `--sigint-timeout` / `--grace-period` /
`--sigkill-timeout` only for how a *target command* is killed, not for delaying the restart
decision itself).

## Shape of the fix

**[DONE]**

`Scheduler.stop(timeout=30.0, grace=0.0)` stops admission. During the grace window, `live.draining` lets in-flight processes finish and record their real outcomes. At expiry the scheduler sets `live.abandoning`, kills the surviving groups and joins workers within the timeout. The server reads seconds from `BLAST_STOP_GRACE`. Missing or invalid values select zero. The launch-agent configuration sets 90 seconds.

## Constraints

**[DONE]**

Regression coverage in `tests/test_stop_grace.py` checks clean and nonzero exits within the window, forced abandonment at expiry, no new admissions, empty shutdown, immediate default shutdown and the server configuration.
