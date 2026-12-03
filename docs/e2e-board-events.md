# Board events: end-to-end test

> **Out of date (2026-11-17).** Agents only work on tasks whose run state is `running` (`blast set <task> --run running`), not tasks tagged `auto`, so the hand-declared tasks below are never picked up. `blast-server` has no `--reviewer` flag (it has `--no-agents`, `--reviewer-model`, `--reviewer-timeout`), and the implementer now runs by default (`--no-implementer` opts out). The helper `scripts/e2e_board_events.py` no longer imports (it needs `blast.harness.decision`, which is gone). The doc and script should be rewritten or deleted together. Since 2026-11-21 the deliberation commands it uses (`bb record`, `bb decide`, `declare --budget`) no longer exist; see [work-item forms](design/work-item-forms.md).

Manual checks for [board events](design/board-messages-events.md) with real `claude -p`
reviewer runs. Each reviewer round costs about $0.20–0.30 and takes 20–60s.

Run everything from the `board-events-v2` worktree with `uv run`. It uses the worktree's own
`.venv`, so the branch is tested even when the global `blast` points at `main`. The reviewer's
children use the same install: the runner puts this Python's `bin/` first on their `PATH`.

## 0. Setup

All state lives under `.e2e/` in the worktree (gitignored). In every terminal you use:

```bash
cd ~/Claude/blast/.worktrees/board-events-v2
export BLAST_HOME=$PWD/.e2e/home BLAST_PROJECT=e2e BLAST_AUTHOR=e2e-architect
export BLAST_EMBED_URL=http://127.0.0.1:8766         # the e2e server below, inherited by agents
e2e() { uv run python scripts/e2e_board_events.py "$@"; }   # e2e status | e2e runs
```

**A test repo with a planted bug.** `get()` never refreshes recency, so this is FIFO, not LRU:

```bash
rm -rf .e2e && mkdir -p .e2e/repo && cd .e2e/repo
cat > cache.py <<'EOF'
"""A bounded LRU cache."""
from collections import OrderedDict


class LRUCache:
    def __init__(self, capacity: int):
        self.capacity = capacity
        self.data = OrderedDict()

    def get(self, key, default=None):
        return self.data.get(key, default)

    def put(self, key, value):
        self.data[key] = value
        self.data.move_to_end(key)
        if len(self.data) > self.capacity:
            self.data.popitem(last=False)
EOF
git init -q && git add . && git commit -qm "LRU cache"
cd ../..
```

**The project and two tasks:**

```bash
uv run blast project init e2e --root .e2e/repo --name "board events e2e"

uv run blast bb declare "Is cache.LRUCache a correct LRU?" --task t_e2e_review \
  --target "ship or fix LRUCache" --constraint "pure Python" --budget 6
uv run blast bb declare "Pick a TTL policy for the cache" --task t_e2e_fresh \
  --target "a TTL design" --budget 3
```

**An author turn for the reviewer to review.** A PROPOSE by `e2e-architect`, then CONTINUE:

```bash
uv run blast bb record t_e2e_review --kind propose --summary "cache.LRUCache is a correct LRU: get() refreshes \
recency, put() evicts the least recently used entry. Ready to ship."
uv run blast bb decide t_e2e_review continue --summary "Needs an independent review."

e2e status
```

Expect `t_e2e_review: open for: reviewer` and `t_e2e_fresh: open for: explorer`. Nothing
subscribes to explorer, so `t_e2e_fresh` must stay idle in every step.

Later steps say **"add an author turn"**. That means the same two commands, with new wording
each time (the decider's stagnation guard forces STOP on repeated text):

```bash
uv run blast bb record t_e2e_review --kind propose --summary "Round N: LRUCache is correct as-is, ship it."
uv run blast bb decide t_e2e_review continue --summary "Review round N."
```

Start the server in a second terminal (same exports). Add `--reviewer` from step 2 on:

```bash
uv run blast-server --home .e2e/home --port 8766              # step 1: embeddings + dashboard
uv run blast-server --home .e2e/home --port 8766 --reviewer   # step 2 on
```

Dashboard: <http://127.0.0.1:8766/>. While a run is active, the task shows a blue `●` and
the header reads "· reviewer running". Run records never appear as cards.

## 1. Manual round

Server running **without** `--reviewer`:

```bash
uv run python -m blast.harness --home .e2e/home round reviewer t_e2e_review --project e2e
e2e status
```

Expect:
- JSON with `"outcome": "ok"`, `"resumed": false`, and a `result` that CHALLENGEs `cache.py` `get()`.
- On the board: `AGENT_STARTED`, `CRITIQUE` (author `claude-reviewer`), `DECIDER_CHECK`, `AGENT_FINISHED ok`.
- `status`: `t_e2e_review` is no longer open for reviewer (its own CRITIQUE closed the turn).
- `uv run blast bb show t_e2e_review` shows no `AGENT_*` entries.

## 2. Server dispatch and session resume

Restart the server **with** `--reviewer`, then add an author turn.

Expect:
- Within a few seconds the server log shows `reviewer e2e:t_e2e_review: ok ... resumed`.
- `status` shows the new run with the same session id as step 1 and `resumed`.
- `t_e2e_fresh` gets no run.

## 3. Concurrency exclusion: manual vs. server

Add an author turn, wait for `status` to show `ACTIVE: reviewer pid ...`, then right away:

```bash
uv run python -m blast.harness --home .e2e/home round reviewer t_e2e_review --project e2e
```

Expect: `"ran": false, "skipped": "reviewer run b_... (pid N) is already active on task ..."`.
Nothing is written to the board.

## 4. Shutdown abandons live runs

Add an author turn. While the run is `ACTIVE`, stop the server with Ctrl-C (or `kill -TERM`).

Expect:
- Log: `stopping: killed 1 agent run(s)`, then `abandoned`.
- `e2e runs` shows `-> abandoned {'subtype': 'exit_-9', ...}`.
- `pgrep -fl "claude -p"` shows nothing.

Restart with `--reviewer`. The PROPOSE is still unreviewed, so the server retries it (attempt 2
of 2). The abandoned run did not finish `ok`, so this run starts a **new** session.

## 5. Timeout kills the process group

```bash
uv run blast-server --home .e2e/home --port 8766 --reviewer --reviewer-timeout 8
```

Then add an author turn.

Expect: after about 8s, `outcome timeout` in the log and in `e2e runs`, and no `claude -p` left
running. The server retries once more (also timing out), then stops: see step 6.

## 6. Retry cap

After two failed runs (`error`, `timeout` or `abandoned`) since the last domain entry, the
task is not open for the reviewer:

```bash
e2e status        # t_e2e_review: "open for: -"
```

Adding an author turn writes a new domain entry, which resets the count, and the server picks the
task up again. A cheap way to cause `error` runs: `--reviewer-model no-such-model`.

## 7. Crash recovery (dead pid)

Simulate a runner killed with SIGKILL: no `AGENT_FINISHED` gets written.

```bash
# add an author turn; the server (with --reviewer) picks it up
pkill -9 -f "bin/blast-server --home .e2e/home"
pkill -9 -f "claude -p Take one reviewer turn"  # the agent's process dies too
e2e runs                                       # last run: UNFINISHED
e2e status                                     # no ACTIVE run: the pid is dead
```

Restart the server with `--reviewer`. Expect a new run straight away (it counts as attempt 2).
You don't have to wait for the timeout to expire.

If the agent was killed *after* writing its CRITIQUE but before `decide`, the turn is orphaned:
`status` shows the task open for `reviewer`, and the next run's work is `{'kind': 'finish'}`.
It finishes the decider check instead of reviewing again.

## Reset

Re-run step 0 (it starts with `rm -rf .e2e`). Stop the server first.
