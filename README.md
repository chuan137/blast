# blast

File-backed shared memory and task queue for multi-agent workflows.

- **Events**: append-only JSONL log of observations with metadata
  (repo, task, author) and a sentence embedding. Queries filter on
  metadata, then rank by cosine similarity.
- **Tasks**: append-only task log with atomic claims (`flock`), leases,
  dependencies and completion.

All state lives in `$BLAST_HOME` (default `~/.blast`). Long-term memory sits at
the home root and is shared; each project gets its own blackboard, task queue and
`refs/` under `projects/<id>/`:

```
$BLAST_HOME/
  events.jsonl  events.vecs.f32  MEMORY.md     long-term memory, shared
  projects/<id>/
    project.json                               id, repo, repos, roots
    blackboard.jsonl  tasks.jsonl  refs/       this project's working memory
```

## Projects

```bash
blast project init blast                      # register; root = the git root (or cwd)
blast project init infra --root ~/src/infra --repo infra
blast project ls                              # * marks the current one, with open-topic counts
blast project show                            # current project and how it was found
blast project add-root blast ~/src/blast-docs
blast project add-repo infra gateway auth-service
```

Commands find the project from `--project ID`, else `$BLAST_PROJECT`, else the
registered project whose root contains the current directory (the deepest root
wins). There is no default project: `blast bb ...` refuses to run in an
unregistered directory, so two repos never share a board by accident.

A project's `repos` (and primary `repo`) is its long-term-memory scope. Learnings written
by `bb resolve` and `complete_task` are stamped with `repo`, and `mem query` and
`bb show --ltm` search all `project.repos` by default (`--scope all` widens).
Entry ids are per project; cite another project's entry as `<project>:b_...`.

A home created before projects keeps its board at the root; move it with
`blast project migrate <id> --root <repo dir>`. Files are renamed, not
rewritten, so every record and `refs/...` path stays valid.

## Setup

```bash
./setup.sh          # uv sync + download all-MiniLM-L6-v2 into the HF cache
uv run pytest       # ~1s; real-model tests run only if the model is cached
```

## Usage

```python
from blast import BlastEngine

blast = BlastEngine(project="vision")       # default $BLAST_PROJECT; without one, LTM only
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

The CLI and agent setup integrations live in the `blast.cli` package.
Both `blast` and `python -m blast.cli` run the same entry point.

```bash
blast bb ls                                   # this project's open topics
blast bb show t_3d98e3e4                      # bounded turn context + a "next:" line
blast bb record t_3d98e3e4 --kind spike --link tests=b_16733e7a --summary "16/16 repros pass" --attach report.md
blast bb check t_3d98e3e4                     # optional preview of mechanical stop rules
blast bb decide t_3d98e3e4 stop --summary "..." --target-answered
blast bb resolve t_3d98e3e4 --summary "..." --learning "reusable fact"   # scoped to the project
```

`blast --help` and `blast bb <cmd> --help` list every option. Text options take a
literal, `-` (stdin) or `@file`. Exit code 3 means the turn rules refused the write.
Use `blast bb decide` to end a turn; `blast bb check` is an optional read-only
preview, while `decide` enforces the mechanical stop rules when recording the verdict.

General-agent skill installation, once per project:

```bash
uv tool install --editable .                  # puts `blast` on PATH (optional inside this repo: uv run blast)
blast project init blast                      # once per repo, unless already registered
blast setup agent                             # install under .agents/skills/
```

This installs the `blast-blackboard` skill into `.agents/skills/`, where general
agents can discover it. Use `--dir DIR` to target another project, or `--user`
to install into `~/.agents/skills/` for every project.

### Copilot CLI hooks (per repository)

```bash
blast setup copilot                           # skill + .github/hooks/blast.json
blast setup copilot --dir ~/src/other          # target another repository
blast setup copilot --blast-home ./test_blast_home  # choose the hooks' blast home
```

This installs the skill under `.agents/skills/` and configures repository-local
Copilot CLI hooks for macOS/Linux:

| Hook | Does |
|---|---|
| `sessionStart` | injects the session project's open topics through JSON `additionalContext` |
| `agentStop`, `subagentStop` | blocks completion when this session's transcript records an unfinished turn, using the same checks as the Claude hooks |

The hooks use the effective blast home (`--blast-home`, `--home`, `$BLAST_HOME`,
then `~/.blast`) and resolve the project from the session's working directory.
Use `--project ID` to pin an existing project instead. The hook flags apply only
to the hooks, not the agent's shell: when using a custom home or project, also set
`BLAST_HOME` / `BLAST_PROJECT` for the CLI's shell commands.

Re-running setup refreshes blast's hooks without duplicating them and preserves
unrelated hooks. Restart Copilot CLI after installing or updating. Errors append
to `~/.blast-hook.log`; hook failures do not break the session. The main stop hook
blocks once per stop cycle; subagents also have Copilot's continuation limit.
These are local installations: generated hook commands contain absolute paths
for this machine. Each developer should run setup; do not share those paths as a
portable repository configuration.

### Claude Code hooks

Claude Code integration (skill + hooks) remains available separately:

```bash
blast setup claude --blast-home ./test_blast_home   # add --project ID to pin one explicitly
```

This installs the same skill into `.claude/skills/` (the turn
protocol: read, one action, decider, resolve with learnings), merges three hooks
into `.claude/settings.json`, and saves the effective `BLAST_HOME` in the `env`
section of `.claude/settings.local.json`: `--blast-home`, then `--home`, then
`$BLAST_HOME`, then `~/.blast`. It also pins `BLAST_PROJECT` with
`--project` or when the directory matches a registered project. Without a project pin the project is found
from the session's directory; `setup` warns when no project claims it.

| Hook | Does |
|---|---|
| `SessionStart` | lists the session's project's open topics as context (silent when none) |
| `Stop`, `SubagentStop` | blocks ending the session while a turn this session recorded has no decider check, or a STOP it wrote is unresolved, in any project (matched via entry ids in the transcript; blocks once, fails open) |

Use `--user` to install into `~/.claude` for every project. Re-run after upgrading.

For hook diagnostics, set `"BLAST_HOOK_DEBUG": "1"` under `env` in
`.claude/settings.local.json` (`"true"` does not work), then restart Claude Code.
Watch with `tail -f ~/.blast-hook.log`; setup preserves the stderr redirect.
Remove the flag or set it to `"0"` to disable debugging.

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
Topics are replayed from that project's `blackboard.jsonl`, live-refreshed as
agents write, with buttons to extend a topic's budget or resolve it. The page is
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
GET  /api/projects              -> {"projects": [{"id", "repo", "repos", "roots", "open_topics"}, ...], "legacy_board": null}
GET  /api/state?project=ID      -> {"project": "ID", "topics": [...], "files": {...}}
GET  /api/live?project=ID       server-sent events, "refresh" whenever that project's blackboard changes
GET  /api/file?project=ID&path=blast/core.py
                                -> {"path", "filename", "content", "lang", "line", ...}: a workspace file,
                                   read-only, from inside the project's roots (no hidden paths, binaries
                                   or files over 512 KB)
POST /api/topics/extend-budget  {"project": "ID", "topic": "t_...", "additional_turns": 2, "summary": "..."}
POST /api/topics/resolve        {"project": "ID", "topic": "t_...", "status": "RESOLVED|ABANDONED|BUDGET_LIMITED", "summary": "..."}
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
blast wrap -- claude                        # claude with the skill + bus injected and traffic captured (codex: OPENAI_BASE_URL)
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
