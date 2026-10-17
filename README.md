# blast

File-backed shared memory and task queue for multi-agent workflows.

- **Events**: append-only JSONL log of observations with metadata
  (workspace, repo, task, author) and a sentence embedding. Queries filter on
  metadata, then rank by cosine similarity.
- **Tasks**: append-only task log with atomic claims (`flock`), leases,
  dependencies and completion.

All state lives in `$BLAST_HOME` (default `~/.blast`).

## Setup

```bash
./setup.sh          # uv sync + download all-MiniLM-L6-v2 into the HF cache
uv run pytest       # ~1s; real-model tests run only if the model is cached
```

## Usage

```python
from blast import BlastEngine

blast = BlastEngine()
blast.push_event("NPU needs 64-byte aligned tensors", category="constraint", repo="vision-driver")
blast.query_events("tensor padding", filter_repo="vision-driver", top_k=3)

blast.register_task("quantize", "Quantize the model", dependencies=["export"])
task = blast.claim_task("worker-1", lease_secs=300)
blast.complete_task(task["task_id"], "worker-1", {"artifact": "model.rknn"})
```

## Agents: `blast` CLI, skill and hooks

Agents drive the blackboard turn loop through the `blast` CLI (a bash tool), so
they need no Python glue. Every write goes through `BlastEngine`, which enforces
one action per turn, the decider step, the budget and the mechanical stop rules.

```bash
blast bb ls                                   # open topics
blast bb show t_3d98e3e4                      # bounded turn context + a "next:" line
blast bb spike t_3d98e3e4 --idea b_16733e7a --finding "16/16 repros pass" --attach report.md
blast bb check t_3d98e3e4                     # mechanical stop rules
blast bb decide t_3d98e3e4 stop --reason "..." --target-answered
blast bb resolve t_3d98e3e4 --conclusion "..." --learning "reusable fact" --repo blast
```

`blast --help` and `blast bb <cmd> --help` list every option. Text options take a
literal, `-` (stdin) or `@file`. Exit code 3 means the turn rules refused the write.

Claude Code integration (skill + hooks), once per project:

```bash
uv tool install --editable .                  # puts `blast` on PATH (optional inside this repo: uv run blast)
blast setup claude --blast-home ./test_blast_home
```

This installs the `blast-blackboard` skill into `.claude/skills/` (the turn
protocol: read, one action, decider, resolve with learnings), merges three hooks
into `.claude/settings.json`, and pins `BLAST_HOME` in `.claude/settings.local.json`:

| Hook | Does |
|---|---|
| `SessionStart` | lists open topics as context (silent when none) |
| `Stop`, `SubagentStop` | blocks ending the session while a turn this session recorded has no decider check, or a STOP it wrote is unresolved (matched via entry ids in the transcript; blocks once, fails open) |

Use `--user` to install into `~/.claude` for every project. Re-run after upgrading.

## Server

Loading the model costs a few seconds per process. For many short-lived
agents, run one server that keeps the model in memory. The same process
serves the dashboard:

```bash
uv run blast-server                          # http://127.0.0.1:8765, localhost only
uv run blast-server --home ./test_blast_home # inspect another blast home
uv run blast-server --no-embed               # dashboard only, no model load
uv run blast-server --host 0.0.0.0            # also reachable from other devices on your network
```

The dashboard is up immediately; the model (20+ s) loads in the background.
`/health` reports `"status": "loading"` meanwhile, and `/embed` calls wait for
the load to finish, so agents started early share it instead of each loading
their own copy. If the model fails to load, the dashboard keeps running and
`/health` returns 503.

Open http://127.0.0.1:8765/ for the deliberation inspector: topics replayed
from `blackboard.jsonl`, live-refreshed as agents write, with buttons to
extend a topic's budget or resolve it. The page is `blast/static/dashboard.html`.

`BlastEngine()` picks the embedding backend automatically:

| `BLAST_EMBED_URL` | Backend |
|---|---|
| unset | the server on 127.0.0.1:8765 if it has a model loaded, else in-process |
| `local` | always in-process |
| `http://host:port` | always that server; errors if it is down |

Task operations never load a model.

HTTP API (JSON; POST bodies need `Content-Type: application/json`):

```
GET  /health                    -> {"status": "ok" | "loading", "model": "all-MiniLM-L6-v2", "dim": 384, "blast_home": ...}
                                   (503 if the model failed to load or with --no-embed)
POST /embed                     {"texts": ["..."]} -> {"model": ..., "dim": 384, "embeddings": [[...]]}
GET  /api/state                 -> {"topics": [...], "files": {...}}
GET  /api/live                  server-sent events, "refresh" whenever the blackboard changes
POST /api/topics/extend-budget  {"topic": "t_...", "additional_turns": 2, "reason": "..."}
POST /api/topics/resolve        {"topic": "t_...", "status": "RESOLVED|ABANDONED|BUDGET_LIMITED", "conclusion": "..."}
```

There is no auth: anything that can reach the port can write to the
blackboard. Keep the default localhost bind unless you trust your network;
with `--host 0.0.0.0` the server logs the address to open from other devices.

Every event stores the model id it was embedded with; queries skip events from
a different model, so switching models never mixes incompatible vectors.
