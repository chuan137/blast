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
make install                        # macOS: puts `blast` on PATH and starts the dashboard, http://127.0.0.1:8765
blast project init blast            # register the repo (once)
blast setup claude                  # install /blast, /blast-create-fleet, and /lead for Claude
blast autocompletion zsh --install  # enable Tab completion for new zsh sessions
```

This is the production setup: `make install` installs a copy of the repo (not editable). Run it
again after each update. Without launchd (not macOS):
`uv tool install --force --reinstall-package blast .`, then start `blast-server`.
To work on blast itself, see [Development](#development).

## Development

```bash
uv sync           # or, in your own virtualenv: pip install -e .
make dev          # server in the foreground on 0.0.0.0:8765, restarts on .py changes
uv run pytest
```

Both installs are editable: `blast`, `blast_data` (`data/`) and `blast_data.static` (`static/`)
are read from the working tree, so `make install` is not needed. `make dev` always runs in the
repo's `.venv` (through `uv run`). Use `uv run blast ...` for the matching CLI; a plain `blast`
may be the installed production copy.

`make dev` uses the same port and blast home as the production server, so stop that one first
(`make uninstall`; `make install` brings it back).

| What you edit | When it takes effect |
|---|---|
| `static/` | next request (reload the page); new Tailwind classes need `scripts/tailwind/build.sh` |
| `.py` under `blast/` | `make dev` restarts the server; the CLI picks it up on its next call |
| `data/prompts/**/*.md` | next prompt that is built |
| `data/prompts/**/*.yaml` | restart (parsed once, then cached) |
| `data/fleets/` | next time the fleet is loaded (changed files are detected) |
| `data/pipelines/` | prompts on the next run; engines and retries need a restart |
| `data/schemas/`, `blast/policy/runtimes.yaml` | restart (cached) |
| `data/skills/blast/` | run `blast setup claude` again (it copies the file) |
| `pyproject.toml` (dependencies, packages) | `uv sync` or `pip install -e .` again, then restart |

To restart by hand, press Ctrl-C and run `make dev` again.

## Testing and TDD

See the [test guide](tests/README.md) for test selection, TDD handoffs, and serial and parallel commands.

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
blast bb context t12                           # earlier cards and document summaries
blast bb refs t12 design.md                    # read one document in full
blast bb report t12 --item audit --summary "16/16 repros pass" --field findings="…"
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
live-refreshed, with buttons to extend a budget or resolve. Page: `static/dashboard.html`.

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

`make install` installs this repo with `uv tool install` and runs the whole server on the host
as a launchd agent: dashboard and API on `127.0.0.1:8765`, the embedding model on the Apple
GPU, and the agents (planner, explorer, implementer, reviewer), which need the host's `claude`
CLI and repos. It starts at login and launchd restarts it if it dies.

This is the production service and runs the installed copy: the source tree does not affect it.
To deploy an update, run `make install` again, which rebuilds, reinstalls and restarts it.
For development use [`make dev`](#development) instead.

```bash
make install      # install, copy scripts/com.blast.server.plist to ~/Library/LaunchAgents, restart; safe to re-run
make uninstall    # stop and remove the service (the `blast` commands stay installed)
tail -f /tmp/blast-server.log
```

The plist runs `/Users/D067954/.local/bin/blast-server` with `/Users/D067954/Claude/blast` as
working directory; edit those paths if yours differ. It binds `0.0.0.0` and there is no auth.

A restart gives agent runs in flight 90 s to finish. The rest are killed (they end `abandoned`
and the harness retries them), so avoid running `make install` while an agent is working.

## Capture -> gate -> write (extractor, pipeline, event bus)

Memory can also be written from what agents do, without the agent remembering to. An
**extractor** captures model traffic and publishes each finished agent turn on an
**event bus**; a **pipeline** follows the bus, asks a light model "anything worth
keeping here? yes/no", and only for a yes has a real model write candidate memories into the
project's staging store (`blast mem staging`). Candidates are not in LTM until the
[audit](#audit-and-memory-index) promotes them.
Design: `docs/design/extract-pipeline.md`.

The two prompts, the output form, the default engines and the retry settings live in `data/pipelines/ltm/`.
To customise them, copy that whole directory to `$BLAST_HOME/pipelines/ltm/` (all of `pipeline.yaml`,
`gate.md`, `SKILL.md`) and edit the copy. Restart to apply a change to engines or retries.

```bash
blast wrap -- claude                         # claude with traffic captured
blast learn run                              # gate claude:haiku, writer claude:sonnet -> staging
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

Candidates keep the turn's project, session and task, and an id derived from the turn, so a
turn handled twice stages nothing twice. The
pipeline's position is saved in `bus/cursors/pipeline.json`, and each turn's progress in
`pipelines-state/ltm/<consumer>/`.

A failed turn is retried with backoff; after 3 counted attempts it is `dead` (outages alone
do not count). `blast learn status` shows states, skip reasons, dead turns with their last
error, and engines that are being held back.

The pipeline can also read session transcripts: of `explorer` board runs (Claude Code and Codex) and of
your own Claude Code conversations (`lead`), each project's into its own memory. Both are **off** by default.

1. Check a dry run first, and have a person approve the result:
   `blast learn run --include lead,explorer --once --from-start --dry-run /tmp/memories.jsonl`
   (reads the transcript turns already on the bus; `--include` works only with `--dry-run`).
2. In your copy of the skill, set `inputs.explorer.enabled` or `inputs.lead.enabled` in `pipeline.yaml`;
   `projects: null` means every registered project.

Each input has its own prompts in `inputs/<name>/`, so copy the whole skill directory.

Only turns that end after an input is switched on are read. `blast learn status` shows, per project, what
was collected and why turns were skipped (`input_off`, `project_not_allowed`, `before_enabled`,
`credential`). A turn that carries a credential is never sent to a model, but the check knows only common
formats and cannot find every secret. Details: `docs/design/extract-pipeline.md`.

```bash
blast learn status                  # add --json for scripts
blast learn retry ev1234            # a dead unit, as status lists it
blast learn retry --all-dead        # --consumer NAME for another consumer
```

### Audit and memory index

The audit asks a model, which can only read a copy of the repository, whether each candidate is true,
new and reusable; it promotes, merges, supersedes or drops it, and logs why in
`projects/<id>/staging/audit.jsonl`. It costs money.

```bash
blast mem audit [--task t12 | --lead] [--model sonnet]   # audit pending candidates now
blast mem audit --dry-run                                # asks the model, changes no memory
uv run blast-server --learn                              # also audits each task once it is closed
```

Agents can be told what is in LTM by a short project index, `projects/<id>/MEMORY_INDEX.md`: at most
40 lines and 6000 characters, one line (150 characters) per audited or person-written memory. It goes
into the system prompt of workers, directors and comment turns (not Buddy, and not your own Claude Code
session). It is **off** by default; turn it on in `$BLAST_HOME/settings.json`:

```json
{"ltm": {"index_inject": true}}
```

Agents read a full memory with `blast bb ref e_...`; isolated (SRT) runs see only the lines. Older
pipeline memories, and records that do not show whether a person or an agent wrote them (such as
`bb resolve --learning`, or a `mem replace` not typed at your own terminal), are not listed.

