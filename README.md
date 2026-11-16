# blast

File-backed shared memory and blackboard for multi-agent workflows.

- **Events**: append-only JSONL log of observations with metadata
  (repo, task, author) and a sentence embedding. Queries filter on
  metadata, then rank by cosine similarity.
- **Blackboard**: per-project append-only log of tasks, turns and decider
  verdicts; agent runs are recorded on it as `AGENT_STARTED` / `AGENT_FINISHED`.

All state lives in `$BLAST_HOME` (default `~/.blast`). Long-term memory sits at
the home root and is shared; each project gets its own blackboard and
`refs/` under `projects/<id>/`:

```
$BLAST_HOME/
  events.jsonl  events.vecs.f32  MEMORY.md     long-term memory, shared
  projects/<id>/
    project.json                               id, repo, repos, roots
    blackboard.jsonl  refs/       this project's working memory
```

## Projects

```bash
blast project init blast                      # register; root = the git root (or cwd)
blast project init infra --root ~/src/infra --repo infra
blast project ls                              # * marks the current one, with open-task counts
blast project show                            # current project and how it was found
blast project add-root blast ~/src/blast-docs
blast project add-repo infra gateway auth-service
```

Commands find the project from `--project ID`, else `$BLAST_PROJECT`, else the
registered project whose root contains the current directory (the deepest root
wins). There is no default project: `blast bb ...` refuses to run in an
unregistered directory, so two repos never share a board by accident.

A project's `repos` (and primary `repo`) is its long-term-memory scope. Learnings written
by `bb resolve` are stamped with `repo`, and `mem query` and
`bb show --ltm` search all `project.repos` by default (`--scope all` widens).
Tasks are numbered per project (`t12`; commands also take `12`, `#12` or words of the title). The board holds messages (what agents and people say: `t12.3` is the third message of `t12`) and events (task metadata, step starts, agent runs: `t12#2`), numbered in two separate series; `blast bb show` prints the messages and `blast bb show --all` interleaves the events. Ids are per project; cite another project's message as `<project>:t12.3`.

A home created before projects keeps its board at the root; move it with
`blast project migrate <id> --root <repo dir>`. Files are renamed, not
rewritten, so every record and `refs/...` path stays valid.

## Setup

```bash
./setup.sh          # uv sync + download all-MiniLM-L6-v2 into the HF cache
uv run pytest       # self-contained tests; no external model cache or tools required
uv run pytest -m integration tests/integration  # opt-in external setup tests
uv run pytest -m "" # all tests
```

Tests in [`tests/integration/`](tests/integration/) need a cached
`all-MiniLM-L6-v2` model, Node.js, or OpenSSL, depending on the test. They skip
when their prerequisite is missing; model tests run offline and never download
weights. The default suite retains tests backed by mocks, temporary files,
and locally started fake servers.

## Usage

```python
from blast import BlastEngine

blast = BlastEngine(project="vision")       # default $BLAST_PROJECT; without one, LTM only
blast.push_event("NPU needs 64-byte aligned tensors", category="constraint", repo="vision-driver")
blast.query_events("tensor padding", filter_repo="vision-driver", top_k=3)
```

## Agents: `blast` CLI, skill and hooks

For a task-oriented guide (the `/blast` skill in Claude Code, auto mode with
background agents, wrapped sessions, autocompletion) see
[`docs/agent-cli.md`](docs/agent-cli.md).

Agents drive the blackboard turn loop through the `blast` CLI (a bash tool), so
they need no Python glue. Every write goes through `BlastEngine`, which enforces
one action per turn, the decider step, the budget and the mechanical stop rules.

The CLI and wrap integrations live in the `blast.cli` package.
Both `blast` and `python -m blast.cli` run the same entry point.

```bash
blast bb ls [--tag backlog]                   # this project's open tasks, optionally filtered by tag
blast set t12 --tag backlog,ui                 # tags are labels: no turn, no reopening; also set with declare --tag
blast set t12 --run running --max-cost 5       # how a task runs: run state, cost cap, attempts, models (no option shows them)
blast bb show t12                             # bounded turn context + a "next:" line
blast bb record t12 --kind spike --link tests=t12.1 --summary "16/16 repros pass" --attach report.md
blast bb check t12                            # optional preview of mechanical stop rules
blast bb decide t12 stop --summary "target and constraints are met"
blast bb resolve t12 --summary "..." --learning "reusable fact"   # scoped to the project
```

`blast --help` and `blast bb <cmd> --help` list every option. Text options take a
literal, `-` (stdin) or `@file`. Exit code 3 means the turn rules refused the write.
Use `blast bb decide` to end a turn; `blast bb check` is an optional read-only
preview, while `decide` enforces the mechanical stop rules when recording the verdict.

For a wrapped Claude Code run, setup is not needed:

```bash
uv tool install --editable .                  # puts `blast` on PATH (optional inside this repo: uv run blast)
blast project init blast                      # once per repo, unless already registered
blast wrap -- claude
```

When blackboard injection is enabled (the default) and the working directory
resolves to a Blast project, `blast wrap` appends the Blast session context to
Claude's system prompt, and injects the `blast-blackboard` skill, `Stop` and
`SubagentStop` hooks, and the needed permissions for that run only. The skill
and settings live in a temporary plugin directory;
existing agent settings and installed skills are not changed. Other agents run
through the traffic-capturing proxy, but do not receive this Claude Code
injection. Use `--no-blackboard` to disable injection.
Standing instructions for wrapped sessions go in `instructions.md`: the one in
`BLAST_HOME` (`~/.blast/instructions.md`) applies to every project, and the one in
a project's dir (`~/.blast/projects/<id>/instructions.md`) to that project only.
Both are appended after the session context, global first, when they exist.
Claude is captured as its `HTTPS_PROXY`, with a CA made for each run that it
trusts through `NODE_EXTRA_CA_CERTS` (this needs `openssl` on PATH). Its base URL
stays `api.anthropic.com`, so Remote Control keeps working. Only traffic to the
API host is intercepted; other connections pass through a plain tunnel. With an
`ANTHROPIC_BASE_URL` already set (or `--upstream`), `ANTHROPIC_BASE_URL` is pointed at the
proxy instead, which relays to the original URL and turns Remote Control off.
By default, `blast wrap` writes each run's structured events to
`$BLAST_HOME/sessions/<session-id>/events.jsonl` (`~/.blast/sessions/` by
default) and continues publishing them to the shared bus for `blast learn run`.
Raw capture logging is off by default. Pass `--log` to write replayable raw
traffic to `$BLAST_HOME/sessions/<session-id>/capture.jsonl`, or pass
`--log-file FILE` to enable it at a custom path. Session events remain
available regardless of raw logging. Raw captures
contain the API requests and responses sent through the proxy, which may include
prompts and model output; they are separate from Claude Code's own transcript.
The event path and raw capture status/path are printed when the run starts.

`blast setup claude` is still available to configure the effective `BLAST_HOME`
and `BLAST_PROJECT` in Claude's local settings when needed, for example:

```bash
blast setup claude --blast-home ./test_blast_home   # add --project ID to pin one explicitly
```

This command only configures environment variables; it does not install a skill
or write hooks/permissions. It preserves unrelated settings. Without an explicit
project pin, it uses the project registered for the target directory when one
matches, otherwise Claude resolves the project from its working directory.
Restart Claude Code to load changed environment settings.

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

Open http://127.0.0.1:8765/ for the deliberation inspector: one server shows
every project of the home, picked from the header (`?project=ID` links to one).
Tasks are replayed from that project's `blackboard.jsonl`, live-refreshed as
agents write, with buttons to extend a task's budget or resolve it. The page is
`blast/static/dashboard.html`.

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
GET  /api/projects              -> {"projects": [{"id", "repo", "repos", "roots", "open_tasks"}, ...], "legacy_board": null}
GET  /api/state?project=ID      -> {"project": "ID", "tasks": [...], "files": {...}}
GET  /api/live?project=ID       server-sent events, "refresh" whenever that project's blackboard changes
GET  /api/file?project=ID&path=blast/core.py
                                -> {"path", "filename", "content", "lang", "line", ...}: a workspace file,
                                   read-only, from inside the project's roots (no hidden paths, binaries
                                   or files over 512 KB)
POST /api/tasks/extend-budget  {"project": "ID", "task": "t12", "additional_turns": 2, "summary": "..."}
POST /api/tasks/resolve        {"project": "ID", "task": "t12", "status": "RESOLVED|ABANDONED|BUDGET_LIMITED", "summary": "..."}
GET  /api/bus                   -> {"channels": [{"name", "bytes"}, ...]}
GET  /api/bus/CHANNEL           server-sent events, one per bus event (?since=ID|end, ?types=a,b, ?follow=0;
                                   resumes from Last-Event-ID)
POST /api/bus/CHANNEL           {"type": "turn.extracted", "data": {...}, "source": "..."} -> {"event": {...}}
```

`project` may be omitted while the home has a single project.

There is no auth: anything that can reach the port can write to the
blackboard and read text files under the project's roots. Keep the default localhost bind unless you trust your network;
with `--host 0.0.0.0` the server logs the address to open from other devices.

Every event stores the model id it was embedded with; queries skip events from
a different model, so switching models never mixes incompatible vectors.

## Capture -> gate -> write (extractor, pipeline, event bus)

Long-term memory can also be written from what agents actually do, without the agent
remembering to: an **extractor** captures an agent's model traffic and publishes each
finished agent turn on an **event bus**; a **pipeline** follows the bus, asks a light model
"anything worth keeping here? yes/no", and only for a yes has a real model write the
memories into LTM. Design: `docs/design/extract-pipeline.md`.

```bash
blast wrap -- claude                        # claude with Blast context + skill injected and traffic captured
blast learn run                            # gate claude:haiku, writer claude:sonnet -> long-term memory
uv run blast-server --learn                   # or: the server runs the pipeline in-process
blast bus tail pipeline -f                    # watch decisions and writes
```

The bus is append-only JSONL under `$BLAST_HOME/bus/<channel>.jsonl`; an event's id is
its byte offset, so it is also its resume point. Processes on one machine can use the
files directly; `--bus http://127.0.0.1:8765` (or `$BLAST_BUS_URL`) goes through
blast-server instead (POST to publish, SSE to follow). Channels:

| Channel | Events |
|---|---|
| `extract` | `session.started`, `exchange.captured` (one model call), `turn.extracted` (the pipeline's input), `session.ended` |
| `pipeline` | `gate.decided`, `memory.written`, `write.empty`, `stage.failed` (each with `turn_id` and `ref` = the turn's event id) |

Engines are specs: `claude:<model>` (Claude Code CLI, isolated: no tools, MCP, hooks or
settings), `anthropic:<model>` (`$ANTHROPIC_API_KEY`), `openai:<model>[@<base_url>]`
(any OpenAI-compatible endpoint; default Ollama on localhost, e.g. `openai:qwen2.5:3b`).

```bash
blast learn run --gate openai:qwen2.5:3b --writer claude:sonnet
blast learn run --from-start --once --dry-run /tmp/memories.jsonl   # try it on the backlog, write nothing
blast learn replay ~/.agent_transcripts/session_*.jsonl              # logs from proxy/logger_proxy.py
```

Memories are written with `author="curator"`, the turn's project scope and session, and an
id derived from the turn, so a turn handled twice writes nothing twice. The pipeline's
position is saved in `bus/cursors/pipeline.json`.
