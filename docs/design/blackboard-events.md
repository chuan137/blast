# Blackboard events & agent start time — design

Oct 18, 2026 · @Chuan Miao

## Context

The blackboard is the central coordination point: it emits events for open topics so subscribed agents pick them up, and every agent run records when it started and finished on the board itself. This builds on decisions already made:

- The blackboard is append-only, partitioned per project (`$BLAST_HOME/projects/<id>/blackboard.jsonl`), and synchronized via POSIX `fcntl.flock`.
- Agents (both `blast-server` subscribers and manual CLI runs) coordinate solely through `blackboard.jsonl`.
- Agents may run in parallel across topics: the reviewer is usually single, explore tasks may have several workers.
- Each agent turn runs as a short-lived process (`claude -p`) that exits when its turn ends.
- Scope is kept minimal: no new table, queue, lockfile or `sessions.json`. Run state, active-run locking, retry counts and session mapping all live on the board as entries.

Checked against [`blast/core.py`](../../blast/core.py), [`blast/projects.py`](../../blast/projects.py), [`blast/server.py`](../../blast/server.py), [`blast/dashboard.py`](../../blast/dashboard.py), and the `reviewer-agent` branch.

## Design

Every write to `blackboard.jsonl` advances the board, `blast-server` emits `TopicOpen` for affected topics, and any runner (server subscriber or manual CLI) claims a turn by appending `AGENT_STARTED` under the board's existing `flock` before spawning `claude -p`.

```mermaid
flowchart LR
  A[Entry appended<br/>blackboard.jsonl] --> B[TopicOpen event<br/>project_id, topic_id]
  B --> C[Claim under flock<br/>check open & limit, append AGENT_STARTED]
  C -->|per-role & per-cwd limit| D[Run one agent round<br/>spawned Claude process group]
  D --> E[Exit or killpg on timeout<br/>append AGENT_FINISHED]
  E -->|re-scan open topics across projects| B
```

On timeout the runner kills the agent's process group and writes `AGENT_FINISHED` itself, so a run never stays open or writes late.

### 1. Runs are board entries

Matching the record schema in [`BlastEngine._load_blackboard`](../../blast/core.py) and [`dashboard.replay_blackboard`](../../blast/dashboard.py) (`entry_id`, `topic`, `UPPER_SNAKE_CASE` `action`, `timestamp`):

- `AGENT_STARTED {entry_id, topic, action: "AGENT_STARTED", role, author, session_id, pid, cwd, timestamp}`
- `AGENT_FINISHED {entry_id, topic, action: "AGENT_FINISHED", role, author, session_id, started_id, outcome, cost_usd, timestamp}`

`outcome` is `"ok"`, `"error"`, `"timeout"`, or `"abandoned"`. `started_id` is the `entry_id` of the matching `AGENT_STARTED` (since a resumed session reuses the same `session_id` across multiple runs).

Recording `pid` (the spawned `claude -p` process ID and process-group leader from `Popen(..., start_new_session=True)`) on `AGENT_STARTED` makes the board self-coordinating across both `blast-server` and manual CLI runs:
- **Atomic check-and-start under `flock`:** Before starting a round, the runner opens `blackboard.jsonl` with `LOCK_EX`, verifies no run is active on the topic (and the role is under its limit), calls `Popen(..., start_new_session=True)` to get `proc.pid`, and appends `AGENT_STARTED` before releasing the lock.
- **Liveness via `pid`:** A run is **active** if its `AGENT_STARTED` has no matching `AGENT_FINISHED` (`started_id == entry_id`), `now - timestamp < timeout`, and `os.kill(pid, 0)` succeeds. If the process or runner crashes (`SIGKILL`), `os.kill(pid, 0)` raises `ProcessLookupError`, so the next reader immediately sees the run is dead without waiting for a server restart.
- **Session resumption per `(topic, role, cwd)`:** The runner looks up the latest `session_id` on that topic for the same `role` and `cwd`. If found (and under `max_rounds_per_session`), it passes `--resume <session_id>`; otherwise it generates a new UUID and passes `--session-id <session_id>`.
- **Clean prompt context and UI:** `get_topic_turn_context()` (and `blast bb show` by default) filters out `AGENT_STARTED` and `AGENT_FINISHED` from `subsequent_entries` so agents do not spend prompt tokens on run bookkeeping. `dashboard.replay_blackboard()` folds them into turn/topic run metadata rather than rendering two extra cards per turn.

### 2. Watching boards across projects

Agents append directly to `$BLAST_HOME/projects/<id>/blackboard.jsonl` via the `blast` CLI. `blast-server` tracks `(st_mtime_ns, st_size)` across `projects/*/blackboard.jsonl` (the same check used by `/api/live`), and also triggers immediately when the server itself writes (`/api/topics/extend-budget`, `/api/topics/resolve`, or `AGENT_FINISHED`). Whenever a board changes, the server replays it and emits `TopicOpen(project_id, topic_id)` to subscribed roles.

### 3. When a topic is open for a role

A topic `(project_id, topic_id)` is **open for role R** when all three hold:

1. **No active run on the topic:** `status == "EXPLORING"` and no `AGENT_STARTED` on the topic is currently active (unmatched, within `timeout`, and `os.kill(pid, 0)` alive).
2. **Role turn eligibility:**
   - **Open turn boundary** (`not awaiting_decider`, `not halted_by_decider`, and `turns_used < budget_max_turns`):
     - **`reviewer`:** the last turn-opening entry (`DECLARE_TOPIC`, `DECIDER_CHECK`, or `EXTEND_BUDGET`) is a `DECIDER_CHECK` with `verdict == "CONTINUE"` whose turn action was `PROPOSE` or `SPIKE_RESULT` by `author != reviewer`.
     - **`explore`:** any open turn boundary where `reviewer` is not due (or when no `reviewer` subscriber is enabled).
   - **Orphaned mid-turn recovery:** If `awaiting_decider` or `halted_by_decider` is true and the pending entry is followed in the log by a finished or dead run (`AGENT_FINISHED` or dead `AGENT_STARTED`), that run's `role` is eligible to resume and finish its owed `decide` or `resolve`. (A live interactive CLI turn has no `AGENT_FINISHED` after its action, so the server never interrupts it.)
3. **Bounded retries (`attempts < max_attempts`, default 2):** Count `AGENT_STARTED` entries for `role` after the topic's last domain entry (`DECLARE_TOPIC`, `PROPOSE`, `SPIKE_RESULT`, `CRITIQUE`, `DECIDER_CHECK`, `EXTEND_BUDGET`). Once `attempts >= max_attempts`, the topic is no longer open for `role` until a new domain entry is appended.

### 4. Per-role and per-directory limits

| Role | Max running (global) | Max per project root (`cwd`) |
| --- | --- | --- |
| `reviewer` | 1 | 1 |
| `explore` | N (default 2) | 1 (unless isolated git worktrees are used) |

Active runs across projects are derived from the active `AGENT_STARTED` records on the boards (plus tracked in-memory by `blast-server` for its own child processes so it can signal them on shutdown). The working directory (`cwd`) for a server-spawned run comes from `project.roots[0]` in `project.json`, with `BLAST_PROJECT=project.id` set in the child environment.

When a run exits and `AGENT_FINISHED` is appended, a role slot frees up. The server re-scans **all open topics across projects** for that role, picking up any topic that arrived while the role was at capacity.

### 5. Timeout and crash recovery

Each agent is spawned in its own process group (`start_new_session=True`) with a per-role timeout. On expiry the runner kills the entire process group (`os.killpg(proc.pid, signal.SIGKILL)`) and waits for it to reap before appending `AGENT_FINISHED` with `outcome: "timeout"`. Killing the process group ensures child `bash` or `blast` subshells spawned by `claude -p` cannot write late after `AGENT_FINISHED`, so no fencing token is needed.

On server shutdown (`SIGTERM`/`SIGINT`), the server kills all active child process groups and writes `AGENT_FINISHED` (`outcome: "abandoned"`). If a runner is `SIGKILL`ed before writing `AGENT_FINISHED`, `os.kill(pid, 0)` detects the dead `pid` on the next read and treats the run as expired (`attempts += 1`).

### Deferred

A queue or jobs table, priorities, fencing tokens, several explore workers on one topic, git worktree provisioning for same-repo parallel explore workers, and Postgres. A jobs table can be built from the board entries later if queries get slow.

## Implementation plan

1. ~~Read the current board, the watch loop and the entry schema.~~ *(Done)*
2. ~~Port `blast/reviewer` from `reviewer-agent` onto `main`'s multi-project layout (`projects/<id>/blackboard.jsonl`), pass `project=env.get("BLAST_PROJECT")` in `hook_stop`, and remove `SessionStore` (`sessions.py`).~~ *(Done: `blast/reviewer` is now a `RoleSpec` on `blast/agents`)*
3. ~~Add `AGENT_STARTED` and `AGENT_FINISHED` handling in `BlastEngine._load_blackboard`, filtering them from `get_topic_turn_context()` / `blast bb show` and folding them in `dashboard.replay_blackboard()`.~~ *(Done)*
4. ~~Implement `active_run(topic_state, timeout)`, `is_open_for_role(topic_state, role, max_attempts=2)` and `session_for_role(topic_state, role, cwd)` from board entries, with unit tests covering `pid` liveness, turn boundaries, orphan recovery, and retry caps.~~ *(Done: `blast/runs.py`, `blast/agents/policy.py`, `tests/test_runs.py`)*
5. ~~Update `run_round` to atomically check-and-append `AGENT_STARTED` (with `pid`) under `blackboard.jsonl`'s `flock`, run `claude -p` in a process group (`start_new_session=True`), `os.killpg` on timeout, and append `AGENT_FINISHED` on exit.~~ *(Done: `BlastEngine.start_run`/`finish_run`, `blast/agents/runner.py`)*
6. ~~Add the multi-project board watcher and `subscribe(role, handler)` dispatcher in `blast/server.py`, enforcing per-role and per-`cwd` limits and re-scanning all projects on `AGENT_FINISHED`.~~ *(Done: `blast/agents/dispatch.py`, `blast-server --reviewer`; no `explore` RoleSpec yet)*
7. Test end to end: manual vs. server concurrency exclusion via `AGENT_STARTED`, event dispatch, session resume per role, timeout `killpg`, retry cap, and dead-`pid` crash recovery.

## Open questions (with proposed defaults)

- [ ] **Timeout per role:** Default **600s (10 min)** for `reviewer` (read-only + critique + decide) and **900s (15 min)** for `explore` (benchmarks/test spikes), configurable via CLI flags.
- [ ] **Explore limit N:** Default **N = 2** globally, capped at **1 per project root (`cwd`)** so concurrent workers never clobber the same git working tree or skew benchmark numbers.
- [ ] **When explore work is split, who creates the topics:** **The person or an explicit top-level planner session** via `blast bb declare`, not explore workers autonomously, to prevent recursive topic fan-out.

