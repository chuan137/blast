# blast

File-backed shared memory and blackboard for multi-agent workflows.

- **Long-term memory (LTM)**: append-only JSONL of observations with metadata
  (repo, task, author) and a sentence embedding. Queries filter on metadata, then
  rank by cosine similarity.
- **Blackboard**: per-project append-only log of tasks, work items, reports and task
  settings. Agent runs appear on it as `AGENT_STARTED` / `AGENT_FINISHED`.
- **Server**: one process serving the embedding model, the dashboard and the bus.

## Quick start

```bash
./setup.sh                          # uv sync + download all-MiniLM-L6-v2 into the HF cache
uv tool install --editable .        # puts `blast` on PATH (inside this repo: uv run blast)
blast project init blast            # register the repo (once)
blast setup claude                  # /blast skill, permissions, BLAST_HOME / BLAST_PROJECT
make install                        # the server as a launchd service: dashboard at http://127.0.0.1:8765
                                    # (or in a terminal: uv run blast-server)
```

## Testing and TDD

Choose the smallest test that demonstrates the acceptance criterion. Reuse an existing case
when it already exercises that behavior. Add coverage at another layer when that entry point
has its own contract, such as a CLI exit code or HTTP status.

| What changes | How to test it |
| --- | --- |
| An ID parser, validation rule, or state transition | Mark the test `unit`. Give the rule an input and assert the result. Parameterize boundary values and alternate spellings that exercise the same rule. |
| Behavior exposed by the CLI, HTTP, or a public engine operation | Mark the test `feature`. Exercise the entry point and assert the output, status, or observable state. |
| Behavior that requires a real model, Node.js, or OpenSSL | Mark it `integration`. This can also be a `feature` test. |
| Board writes, item transitions, or replay | Write a minimal regression for the specific failure. At delivery, verify the default ten random walks and the fifty additional `extended` seeds. |

**Planner.** Put the entry point, input, and expected result in the implementer item's constraints
and include `--ref README.md`. For test-first behavior changes, set `--field tdd=tester`.
The delegated tester inherits the parent brief. For an equivalent refactor or test cleanup,
verify the existing behavior directly.

**Tester.** Choose the layer, file, and case from the brief. For example, given two tasks whose
titles contain `rename`, a CLI feature test can run `bb show rename` and assert exit code 2
and both candidates on stderr. Keep case-folding and whitespace examples in the parser's unit
tests. Confirm red with `blast bb test run --cmd "uv run pytest -q <file>::<test>"`.
Record the failing assertion, the missing behavior, and the runner's `tests:` reference.
Resolve setup or collection errors before reporting red.

**Implementer.** Start by making that same test pass. Run affected neighboring tests during
development. For delivery, record the default suite once on the final tree when full
verification is required (`blast bb test run` with the project's default test command).
For board writes, item transitions, or replay, also record the extended seeds with
`blast bb test run --cmd "uv run pytest -m extended tests/test_item_shadow.py"`.

```bash
uv run pytest                                  # default suite, including unclassified tests
uv run pytest -m unit                          # rule and helper tests in the pilot
uv run pytest -m "feature and not extended and not integration"
uv run pytest -m "" tests/test_item_shadow.py   # all 60 seeds and the regression cases
uv run pytest -m integration tests/integration  # need the cached model, Node.js or OpenSSL
uv run pytest -m ""                             # everything
```

The unit/feature pilot covers `tests/test_readable_ids.py` and `tests/test_item_shadow.py`.
An explicit `-m` expression replaces the default marker filter.
Integration tests skip when their prerequisite is missing. Model tests run offline.

## Concepts

All state lives in `$BLAST_HOME` (default `~/.blast`). LTM is at the home root and
shared; each project has its own blackboard under `projects/<id>/`:

```
$BLAST_HOME/
  events.jsonl  events.vecs.f32  MEMORY.md     long-term memory, shared
  bus/                                          event bus channels, cursors
  projects/<id>/
    project.json                                id, repo, repos, roots
    tasks/t<n>/{board.jsonl, settings.json, refs/}   one directory per task
```

### Projects

```bash
blast project init blast                        # root = the git root (or cwd)
blast project init infra --root ~/src/infra --repo infra
blast project ls                                # * = current, with open-task counts
blast project show                              # current project and how it was found
blast project add-root blast ~/src/blast-docs
blast project add-repo infra gateway auth-service
blast project migrate <id> --root <repo dir>    # move a pre-projects board into a project
```

The project comes from `--project ID`, else `$BLAST_PROJECT`, else the registered
project whose root contains the cwd (deepest root wins). There is no default: `blast bb`
refuses to run in an unregistered directory, so two repos never share a board.
`migrate` renames files, so every record and `refs/...` path stays valid (in the pre-project layout).

A project's `repos` is its LTM scope. Learnings from `bb resolve` are stamped with
`repo`; `mem query` and `bb show --ltm` search all `project.repos` (`--scope all` widens).

### Ids

Tasks are numbered per project (`t12`; commands also take `12`, `#12` or words of the
title). A task holds **messages** (what agents and people say: `t12.3`) and **events**
(task metadata, step starts, agent runs: `t12#2`), numbered in separate series.
`bb show` prints messages; `bb show --all` interleaves events. Cite another project's
message as `<project>:t12.3`.

### Python API

```python
from blast import BlastEngine

blast = BlastEngine(project="vision")       # default $BLAST_PROJECT; without one, LTM only
blast.push_event("NPU needs 64-byte aligned tensors", category="constraint", repo="vision-driver")
blast.query_events("tensor padding", filter_repo="vision-driver", top_k=3)
```

## Agents: the `blast` CLI

Task-oriented guide (the `/blast` skill, auto mode, wrapped sessions, completion):
[`docs/agent-cli.md`](docs/agent-cli.md).

Agents drive the blackboard through the CLI, with no Python glue. Every write goes
through `BlastEngine`, which enforces the item state machine and the cost cap.

```bash
blast bb ls [--tag backlog]                    # open tasks, optionally filtered by tag
blast set t12 --tag backlog,ui                 # tags are labels: no turn, no reopening
blast set t12 --run running --max-cost 5       # run state, cost cap, attempts, models (no option: show)
blast bb show t12                              # the task, its items and a "next:" line
blast bb report t12 --item audit --summary "16/16 repros pass" --handoff @report.md
blast bb resolve t12 --summary "..." --learning "reusable fact"
```

`blast --help` and `blast bb <cmd> --help` list every option. Text options take a
literal, `-` (stdin) or `@file`. Exit code 3 means a board rule refused the write.
The CLI lives in the `blast.cli` package; `blast` and `python -m blast.cli` are the same.

### `blast wrap`

```bash
blast wrap -- claude
```

Starts the traffic-capturing proxy and sets the bus and session environment for the
wrapped command. It injects no context, skills, hooks or permissions (use
`blast setup claude`). Other agents run through the same proxy.

- **Capture**: Claude is captured through `HTTPS_PROXY` with a per-run CA trusted via
  `NODE_EXTRA_CA_CERTS` (needs `openssl` on PATH). Its base URL stays
  `api.anthropic.com`, so Remote Control keeps working. Only traffic to the API host is
  intercepted; the rest passes through a plain tunnel.
- **Fallback**: without `openssl`, or with `ANTHROPIC_BASE_URL` / `--upstream` set,
  `ANTHROPIC_BASE_URL` points at the proxy, which relays to the original URL and turns
  Remote Control off.
- **Output**: events go to the bus (`$BLAST_HOME/bus/sessions/<session-id>/`) for
  `blast learn run`. `--log` also writes `events.jsonl` and `proxy.log` there;
  `--log-file FILE` logs elsewhere. Logs contain API requests and responses (prompts,
  model output) and are separate from Claude Code's transcript.

### `blast setup claude`

```bash
blast setup claude --blast-home ./test_blast_home   # add --project ID to pin one
blast setup claude --no-skill                       # environment only
blast setup claude --status                         # show what is configured
blast setup claude --off                            # remove skill and permissions
```

Writes `BLAST_HOME` / `BLAST_PROJECT` into Claude's local settings and installs the
`/blast` skill and permissions. It writes no hooks and keeps unrelated settings. Without a
pin, it uses the project registered for the target directory, else Claude resolves it
from its cwd. Restart Claude Code to load changed environment.

## Server and dashboard

Loading the model costs seconds per process; one server keeps it in memory for many
short-lived agents, and also serves the dashboard.

```bash
uv run blast-server                           # http://127.0.0.1:8765, localhost only
uv run blast-server --home ./test_blast_home  # inspect another blast home
uv run blast-server --no-embed                # dashboard only, no model
uv run blast-server --embed-url http://host:8766   # no model here; forward /embed to another server
uv run blast-server --host 0.0.0.0            # reachable from your network (no auth, see below)
uv run blast-server --learn                   # also run the learning pipeline in-process
```

The dashboard is up immediately; the model (20+ s) loads in the background.
`/health` reports `"loading"` meanwhile and `/embed` waits, so early agents share the
one model. If loading fails, the dashboard keeps running and `/health` returns 503.
With `--embed-url`, the load is retried every 5 s until that server answers.

Open http://127.0.0.1:8765/ for the board inspector: every project of the home, picked
from the header (`?project=ID` links to one); tasks replayed from each `tasks/*/board.jsonl`,
live-refreshed, with buttons to extend a budget or resolve. Page: `blast/static/dashboard.html`.

`BlastEngine()` picks its embedding backend from `BLAST_EMBED_URL`:

| Value | Backend |
|---|---|
| unset | the server on 127.0.0.1:8765 if it has a model loaded, else in-process |
| `local` | always in-process |
| `http://host:port` | always that server; errors if it is down |

Task operations never load a model. Every event stores the model id it was embedded
with, and queries skip events from other models, so switching models never mixes vectors.

**Security.** There is no auth: anything that can reach the port can write to the
blackboard and read text files under the project's roots. Keep the localhost bind unless
you trust the network; with `--host 0.0.0.0` the server logs the address to open.

### HTTP API

JSON; POST bodies need `Content-Type: application/json`. `project` may be omitted while
the home has a single project.

```
GET  /health                    -> {"status": "ok" | "loading", "model": ..., "dim": 384, "blast_home": ...}
                                   (503 on load failure or --no-embed)
POST /embed                     {"texts": ["..."]} -> {"model": ..., "dim": 384, "embeddings": [[...]]}
GET  /api/projects              -> {"projects": [{"id", "repo", "repos", "roots", "open_tasks"}, ...], "legacy_board": null}
GET  /api/state?project=ID      -> {"project": "ID", "tasks": [...], "files": {...}}
GET  /api/live?project=ID       SSE; "refresh" whenever that project's blackboard changes
GET  /api/file?project=ID&path=blast/core.py
                                -> {"path", "filename", "content", "lang", "line", ...}: read-only file from
                                   the project's roots (no hidden paths, binaries or files over 512 KB)
POST /api/tasks/resolve         {"project": "ID", "task": "t12", "status": "RESOLVED|ABANDONED|BUDGET_LIMITED", "summary": "..."}
GET  /api/bus                   -> {"channels": [{"name", "bytes"}, ...]}
GET  /api/bus/CHANNEL           SSE, one per event (?since=ID|end, ?types=a,b, ?follow=0; resumes from Last-Event-ID)
POST /api/bus/CHANNEL           {"type": "turn.extracted", "data": {...}, "source": "..."} -> {"event": {...}}
```

## Run it as a service (macOS)

`make install` runs the whole server on the host as a launchd agent: dashboard and API on
`127.0.0.1:8765`, the embedding model on the Apple GPU, and the agents (planner, explorer,
implementer, reviewer), which need the host's `claude` CLI and repos. It starts at login,
launchd restarts it if it dies, and `watchfiles` restarts it whenever a `.py` file under
`blast/` changes. Static files (`dashboard.html`, `app/*.js`) are read per request: edit
and reload, no restart.

```bash
make install      # copy scripts/com.blast.server.plist to ~/Library/LaunchAgents and start it; safe to re-run
make uninstall    # stop and remove it
tail -f /tmp/blast-server.log
```

The plist runs `/opt/homebrew/bin/uv run` from `/Users/D067954/Claude/blast`; edit those
paths if `uv` or the repo lives elsewhere. It binds `127.0.0.1` only and there is no auth.

A restart kills the agent runs in flight (they end `abandoned` and the harness retries them),
so avoid saving `blast/*.py` or running `make install` while an agent is working. Items that
run in a task's own worktree (`--worktree`) edit `.worktrees/<task>/`, outside the watched
`blast/` directory, so they do not trigger restarts.

## Capture -> gate -> write (extractor, pipeline, event bus)

Memory can also be written from what agents do, without the agent remembering to. An
**extractor** captures model traffic and publishes each finished agent turn on an
**event bus**; a **pipeline** follows the bus, asks a light model "anything worth
keeping here? yes/no", and only for a yes has a real model write memories into LTM.
Design: `docs/design/extract-pipeline.md`.

```bash
blast wrap -- claude                         # claude with traffic captured
blast learn run                              # gate claude:haiku, writer claude:sonnet -> LTM
uv run blast-server --learn                  # or: the server runs the pipeline in-process
blast bus tail pipeline -f                   # watch decisions and writes
```

The bus is append-only JSONL at `$BLAST_HOME/bus/<channel>.jsonl`; an event's id is its
byte offset, so it is also its resume point. Processes on one machine can read the files
directly; `--bus http://127.0.0.1:8765` (or `$BLAST_BUS_URL`) goes through the server
(POST to publish, SSE to follow).

| Channel | Events |
|---|---|
| `extract` | `session.started`, `exchange.captured` (one model call), `turn.extracted` (the pipeline's input), `session.ended` |
| `pipeline` | `gate.decided`, `memory.written`, `write.empty`, `stage.failed` (each with `turn_id` and `ref` = the turn's event id) |

Engines are specs: `claude:<model>` (Claude Code CLI, isolated: no tools, MCP, hooks or
settings), `anthropic:<model>` (`$ANTHROPIC_API_KEY`), `openai:<model>[@<base_url>]` (any
OpenAI-compatible endpoint; default Ollama on localhost).

```bash
blast learn run --gate openai:qwen2.5:3b --writer claude:sonnet
blast learn run --from-start --once --dry-run /tmp/memories.jsonl   # try the backlog, write nothing
blast learn replay ~/.agent_transcripts/session_*.jsonl             # logs from proxy/logger_proxy.py
```

Memories are written with `author="curator"`, the turn's project scope and session, and
an id derived from the turn, so a turn handled twice writes nothing twice. The
pipeline's position is saved in `bus/cursors/pipeline.json`.
