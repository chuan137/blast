# Extractor, two-stage pipeline and event bus

**[PARTIAL]**（提取与两阶段流水线已实现，预筛选、总线保留策略与 gate 训练数据仍待定。）

代码依据：[blast/extract/extractor.py](../../blast/extract/extractor.py) · [blast/bus.py](../../blast/bus.py) · [blast/pipeline/stages.py](../../blast/pipeline/stages.py)。

Oct 20, 2026 · @Chuan Miao

## Context

An early logging proxy showed that an agent's whole session can be captured
at the model-API boundary, with no hooks and for any agent that honours a base-URL variable
(Claude Code, Codex). This turns that capture into a memory source inside the blast lib:

- **Extractor**: the proxy, rebuilt on the standard library, turning raw calls into agent turns.
- **Pipeline**: stage 1, a light model's yes/no gate. Stage 2, a real model writing memories.
- **Event bus**: the interface between them (and anyone else). Append-only channels, served over SSE.

Related: [`board-messages-events.md`](board-messages-events.md) (board records and the server's SSE `/api/live`).

## Flow

**[DONE]**

```mermaid
flowchart LR
  A[agent<br/>claude / codex] -- runtime base URL --> P[capture proxy<br/>blast wrap]
  P -- bytes unchanged --> U[model API]
  P --> X[Extractor<br/>TurnAssembler]
  X -- turn.extracted --> E[(bus: extract)]
  E --> G{Gate<br/>light model<br/>yes / no}
  G -- no --> R[(bus: pipeline)]
  G -- yes --> W[Writer<br/>real model]
  W --> S[StagingSink<br/>candidates wait for the audit]
  S --> Au{Audit<br/>read-only on the repo}
  Au -- promote / merge / supersede --> M[(events.jsonl<br/>long-term memory)]
  Au -- drop --> Lg[(audit.jsonl)]
  Au -- hold --> S
  M --> I[MEMORY_INDEX.md<br/>off by default]
  I -. ltm.index_inject .-> Sys[worker / director / comment<br/>system prompt]
  W --> R
  G --> R
```

<a id="event-bus"></a>

## Event bus (`blast/bus.py`)

**[DONE]**

- One file per channel, `$BLAST_HOME/bus/<channel>.jsonl`; writers append under `flock`.
- Event: `{id, channel, type, data, source, ts}`. `id` = byte offset just past the event's line:
  unique, increasing, and a resume point by itself (`read(channel, since=id)`); no counter file.
- `LocalBus` reads and writes the files (cross-process: in-process wakeups + 0.2 s polling).
  `RemoteBus` is the same interface over blast-server: `POST /api/bus/<ch>` publishes,
  `GET /api/bus/<ch>` streams SSE (`id:` = event id, `event:` = type, `data:` = event JSON),
  resumes from `Last-Event-ID`, reconnects with backoff.
- Consumers keep a `Cursor` (`bus/cursors/<name>.json`): at-least-once, so handlers are
  idempotent. The pipeline saves it as a watermark over its ledger
  ([Failures, retries and state](#failures-retries-and-state)).

## Extractor (`blast/extract`)

**[DONE]**

- `apis.py` reads the three wire formats (Anthropic Messages, OpenAI chat, OpenAI Responses),
  streamed or not, into `Message`/`Response`, stop reasons mapped onto Anthropic's names.
- `turns.py` assembles a turn per conversation (session + first message): each request's new
  non-assistant messages plus the reply, until a reply ends the turn (`end_turn`, `max_tokens`, ...).
  New messages are found against the conversation's main line by message hashes, not by count.
  First sight of a conversation (resumed session) and rewinds take only what follows the last
  assistant message; a retried request adds nothing; an older request logged late (a prefix of
  the main line) is ignored. A new prompt answered in one call is held until the next request:
  Claude Code's side calls (suggestion mode, recap) fork the main line that way and never become
  turns. An uncaptured reply followed by a typed prompt closes the open turn as incomplete.
  `user` is the typed text by block structure: `role: system` messages, tag-only blocks, local
  commands, slash-command bodies and text beside tool results are left out (`context_chars`);
  a slash command counts as `/name args`; mid-turn messages are unwrapped.
  Tool results and inputs are clipped (head + tail); the transcript is capped at 30k chars.
  Requests without tools (title generation, quota checks) are skipped.
- A user message that opens with `<assignment ` (a scheduled agent's task) is a request, not harness
  text: `user` is its `<input_prompt>`, or the whole message without one. `turns`, `textstream` and
  `native` (the host's prompt too) read it alike; other tag-only messages are still left out.
- `ended` is when the turn's last reply finished, from the proxy's time for each exchange or the
  transcript record's timestamp. Without a real time it is null: replayed old logs and the
  `claude -p` / `codex exec` streams carry none, and the clock never stands in.
- A turn carries `entrypoint` (`cli`, `sdk-cli`, ...) when its source says: Claude Code's billing
  header for the proxy, the transcript records for the hook.
- `proxy.py` forwards with urllib (env proxies and system CAs apply), asks upstream for
  `identity` encoding, streams the reply back chunk by chunk, then hands the call to the
  extractor. Capture never raises into the proxy.
- `extractor.py` publishes `exchange.captured` per call (with `kind`: main, side_call, stale,
  no_tools) and `turn.extracted` per turn. Turns and exchanges carry the agent's session id
  (Claude Code's header) in `session_id` and the wrapper's in `run_id`, which joins them with
  `session.started` / `session.ended` (the latter lists `agent_session_ids`). It closes
  turns idle for 5 minutes as `incomplete`, and replays logger_proxy logs (`--log` writes the same format).
- Claude Code uses `textstream` by default: at session close, `textstream.py` extracts user requests,
  reply text, and failed-call context from the exchange log. It publishes `extractor="textstream"`
  alongside the legacy `extractor="turns"` events, which remain available for comparison.
  Without `--log`, captures use a temporary log removed after extraction; `--log` / `--log-file`
  retain the raw log. Other agents use the legacy extractor.
- `blast wrap` ends the same way on a normal exit, SIGHUP (terminal closed) and SIGTERM: it passes the
  signal to the agent (killed after 5 s), publishes the finished turns and `session.ended`. SIGKILL or
  a reboot still loses the textstream turns.
- The hook (`blast hook capture`) does not publish turns of a scripted session (`entrypoint` starting
  `sdk`). A scheduled `native` run's turns that the runner could not publish are still sent on resume,
  and the runner's own native collection is not affected.

## Pipeline (`blast/pipeline`)

**[DONE]**

- CLI, library, and `blast-server --learn` default to consuming `textstream` for Claude Code;
  other agents' legacy turns are still consumed. To process old Claude-only history with no
  textstream events, use `blast learn run --consumer legacy-turns --gate-extractor turns` explicitly.
  Use an independent consumer for old history: the default pipeline advances past skipped legacy
  events. Without an existing legacy cursor, add `--from-start` on the first batch; `--limit N`
  bounds each batch. For a later batch of a rerun, pass `--since` with the next starting id:
  repeating `--from-start --limit N` stops in the same batch. Existing events are not converted
  automatically.
- The prompts, the output form, the default engines and the retry settings are the `ltm` skill,
  `blast/pipelines/ltm/` (`pipeline.yaml`, `gate.md`, `SKILL.md`; [pipeline-skills.md](pipeline-skills.md) §3).
  To customise, copy the whole directory to `$BLAST_HOME/pipelines/ltm/`: it replaces the built-in one, so all
  three files must be there, plus `gate.md` and `SKILL.md` under `inputs/<name>/` for each input `pipeline.yaml`
  lists (a broken symlink there is an error, not a fall back). `blast-server --learn`
  loads the skill before the scheduler starts and exits if it cannot. Nothing is loaded from a repository or the current directory. `engine` and `retry`
  are read at startup (restart to apply a change); the prompts and the form before every attempt. Options
  given on the command line win. External scripts, `source: board`, `trigger` and unknown keys are refused. A
  skill that cannot be loaded stops the run before an attempt is counted (the server's thread retries every
  5s); `learn status` and `retry` still work. The prompts state the output format themselves: nothing is
  generated from the form.
- `Gate` (prompt `gate.md`): the four-point rubric, "most turns are a no", JSON `{"keep", "reason"}`;
  a bare yes/no is accepted too. Empty turns are dropped without a call. A failed call is retried
  by default (`--gate-on-error drop` or `keep` settles the turn instead).
- `Writer` (prompt `SKILL.md`): the rubric, categories `constraint | decision | postmortem |
  observation`, the gate's reason, and the 5 closest existing memories with ids. Returns at most 3
  memories; `supersedes` is kept only for ids it was shown (no blind supersession). The answer is tidied
  (bare list or strings, case, whitespace, duplicates, tag and summary limits), then checked against the
  form. A list with memories of which none is valid is a bad answer and is retried.
- `StagingSink` (the default): candidates, not memories. One directory per project,
  `$BLAST_HOME/projects/<id>/staging/` (`staging/_unscoped/` without a project), mode 0700, files 0600
  ([blast/memory/staging.py](../../blast/memory/staging.py)). `candidates.jsonl` is append-only
  (`CANDIDATE`, then `DECISION`, `ATTEMPT` and `EDIT` lines; the last decision and edit win) under `flock`; an unreadable line is skipped and kept.
  The id is `deterministic_learning_id("pipeline:<turn_id>", i)`, so a turn handled twice adds nothing.
  Existing memories are still read from the official store; `supersedes` is only proposed. A memory whose
  summary or tags hold a credential is refused; excerpts (user 2000, transcript 4000 chars) are redacted,
  then cut. The runner blanks credentials in the writer's answer before it saves it to the ledger.
  Only the [audit](#audit-and-memory-index) turns candidates into long-term memory.
- `blast mem staging` lists (`--status`, `--task`, `--all`), and has `show`, `drop --reason`, `edit ID` (`--summary`, `--category`,
  `--tags`; pending or held only, exit 3 while an audit runs), `import
  FILE --turns FILE` (all or nothing) and `prune [--older-than 30d] [--apply]`: it removes candidates
  decided that long ago, and records those pending over 90 days as dropped (`expired`).
- `MemorySink`: `push_event(author="curator", payload.origin="curator", exist_ok=True)`, scoped by the
  turn's project; not used by the default pipeline. `JsonlSink` for dry runs.
- Freshness: the writer keeps durable facts only and records `payload.source` (actual repo, commit at turn time, task); `blast mem stale`
  lists memories whose files changed since, for `mem retire` / `mem replace`. See [ltm-freshness.md](./ltm-freshness.md).
- Engines: `claude:<model>` (`claude -p`, no tools/MCP/hooks/settings, empty cwd, `BLAST_RUNNER=server`,
  loopback `ANTHROPIC_BASE_URL` dropped so the pipeline never captures itself), `anthropic:<model>`,
  `openai:<model>[@base_url]` (Ollama by default, for a local gate).

## Audit and memory index

**[DONE]** (acceptance run on real candidates still pending)

Code: [blast/memory/staging_audit.py](../../blast/memory/staging_audit.py) ·
[audit_engine.py](../../blast/memory/audit_engine.py) · [audit_watch.py](../../blast/memory/audit_watch.py) ·
[index.py](../../blast/memory/index.py).

- `blast mem audit [--task t | --lead] [--dry-run] [--limit N] [--model M] [--retry-held] [--json]` asks
  `claude -p`, limited to Read/Grep/Glob on an export of the repository's HEAD, about at most 10 candidates
  at a time. Each decision (`promote`, `merge`, `supersede`, `drop`, `hold`) needs quoted evidence, which is
  checked by code. The batch is logged as `planned` in `audit.jsonl` before anything is written.
- The default is `drop`. `promote`, `merge` and `supersede` also need `changes` (1-300 characters): which
  later tasks will act differently. It stays in `audit.jsonl`, not in the memory. A fact the code already
  handles, or a setting name, comment or error message states, counts as `documented`; one that is cheap to
  find out by trying is `not_reusable`. A rule a person stated for later work need not be in the code.
- `hold` (`reason_code` `local_environment`, with a turn quote) is for what depends on this machine's tools,
  versions or setup. The candidate becomes `held` with that reason, writes no memory and is not sent again,
  `--retry-held` included. A person reads it with `blast mem staging --status held`.
- `blast-server --learn` scans the boards and audits the candidates of a closed task.
- A promoted memory has `payload.via="audit"` and an `index_line`. `index.check_line` decides whether a new
  line is acceptable, for the audit and for any later way of promoting:
  - The line as the index renders it (`- ` first, ` (id)` last) has at most `index.MAX_LINE` (150)
    characters, the only limit. The prompt asks for what the batch's longest id leaves of it.
  - `promote`, `merge` and `supersede` carry `scope`, the conditions that limit where the memory holds (`[]`
    if none). Each is in both `summary` and `index_line`, ignoring case and runs of spaces.
  - A hyphenated word with letters and digits in `summary` (`st1-eu-de-3`) is also in `index_line`.
  - A refused decision leaves its candidate pending. `scope` stays in `audit.jsonl`, not in the memory.
    Batches already logged as `planned` are written without these checks.
- The index, `projects/<id>/MEMORY_INDEX.md`, lists the project's visible active memories that were audited
  or written by a person: at most 40 lines and 6000 characters, each a whole line of at most 150 with its id,
  ordered `constraint`, `postmortem`, `decision`, `observation`, then newest first. An over-long line is left
  out (and logged). A person's record counts only if `payload.origin` says how it was written and there is no
  `payload.typed_by`. `blast mem replace` sets it unless it was typed at a terminal with no sign of an agent
  (`BLAST_AUTHOR`, `BLAST_TASK`, `CLAUDECODE`, `CODEX_THREAD_ID`) and the author is `human`; `bb resolve --learning` records have neither and are not listed.
- It is rebuilt after an audit, and on read when `events.jsonl` has changed (so retire and replace apply).
- The setting `ltm.index_inject` (default `false`) adds it to the system prompt of worker, director and
  comment runs. It says that the code wins over a memory and how to read one (`blast bb ref e_...`); an
  SRT run is told not to fetch. If it cannot be read, the role starts without it. Buddy and the lead
  session do not get it.

### A person's review (dashboard API)

Code: [blast/memory/staging_review.py](../../blast/memory/staging_review.py). `project` is a query parameter.
POST bodies are JSON (`Content-Type: application/json`); there is no login.

| Route | Input | Result |
|---|---|---|
| `GET /api/memories/staging` | `status` (default `all`), `task` | `{project, counts, candidates}`, newest first, no excerpts; `counts` follow `task`, not `status` |
| `GET /api/memories/staging/item` | `id` | `{candidate, audits}`; `audits` are the `audit.jsonl` lines of every run that names the id, oldest first |
| `POST /api/memories/staging/promote` | `{id, status, summary, category, index_line}` | `{id, status}`; from `pending`, `held` or `dropped` |
| `POST /api/memories/staging/drop` | `{id, status, reason}` | `{id, status}`; from `pending` or `held` |

Errors: 400 bad input (nothing written), 404 no such candidate in this project, 409 (below), 503 no working
embedder (promote only; checked before anything is logged), 500 logged but not written.

- `status` in the body is the status the person saw. 409 if the candidate has another one, if the action is
  not allowed from it, if an audit holds the lock, or if an unfinished write already left a memory that the
  request would contradict.
- Locks: `audit.lock` first (not waited for), then the staging `lock` for each read and write, the same
  order as `run_audit`. The candidate's status is read and compared under `audit.lock`.
- A promote writes the memory under the candidate id with author `human` and `payload.origin="dashboard"`
  (no `via`), so the index lists it. `index.check_line` applies with an empty `scope`.
  `proposed_supersedes` is shown, never carried out.
- A write is logged as `planned` with trigger `human`, carried out, then `applied`. A retry or the next audit
  finishes one that died, unless the candidate was decided again since (e.g. `mem staging drop`). A promote
  embeds its text once, before `planned`. A person's decision wins over a model decision on the same candidate that is not
  written yet. The drop reason is redacted.

## Transcript inputs

**[DONE]** (off by default)

The `inputs` key of `pipeline.yaml` opens two sources read from the agents' session transcripts
([blast/extract/scan.py](../../blast/extract/scan.py)); rules in [pipeline-skills.md](pipeline-skills.md) §6.1.

```yaml
inputs:
  explorer: {enabled: false, projects: null} # explorer runs; null: every registered project
  lead: {enabled: false, projects: [blast]}  # your own conversations
```

- **Before turning one on**, a person checks a dry-run result: kept rate, memory quality, cost and
  that no credential got through. `blast learn run --include lead,explorer --once --from-start
  --dry-run out.jsonl` reads the transcript turns already on the bus, whatever the switches say
  (`--include` needs `--dry-run`, else exit 2). It does not scan and has no start time; project and
  credential checks apply.
- To turn one on, copy `blast/pipelines/ltm/` to `$BLAST_HOME/pipelines/ltm/` and set `enabled: true`.
  Switches are re-read every 30 s. Editing `pipeline.yaml` restarts units that have no writer output.
- While one is on, the pipeline scans every 30 s (first thing under `--once`) and reads only transcript
  turns. A scan error is logged; registered units go on. Only the `pipeline` consumer scans; a dry run
  or another consumer does not.
- **What `explorer` reads** (only runs of the `explorer` role): Claude Code transcripts of runs that are not isolated; Codex rollouts
  under `runs/<project>/<task>/explorer/codex_home/sessions/`; and the copies of isolated runs (below).
  `lead` reads Claude Code only, the session's main file without sidechain records; interactive sessions
  under `~/.codex` are never read. Only the projects of an open input are looked at.
- **Prompts**: each input has `inputs/<name>/gate.md` and `SKILL.md`; the pair at the root serves turns
  read while every input is off.
- **Codex rollouts** (`CodexRollout`): a turn runs from `task_started` to `task_complete`; its id
  comes from the thread id and Codex's turn id. Request, reply and tool calls come from the
  `item_completed` events, so injected context and `AGENTS.md` messages are not requests.
- **Codex attribution**: project, task and role from the path; the run (and item) is the one in
  progress when the turn began, else the one that ended within the 60 s before. The board's session
  id is often not the thread id, so it is not used. Runs of different items in progress at once, or
  no run at all: the turn is skipped and counted (`codex_unattributed`).
- **Not readable**, counted per run: `transcript_copy_failed`, `srt_isolated` (an SRT run from
  before copies), `codex_transcript_missing`, `transcript_missing` (also a copy removed after 30
  days before it was read), `no_turn`.
- **Start**: only turns that ended after the input was opened for the project, also under `--from-start`
  and `--since`. A project added later counts from when it was added.
- **Skip reasons**: `input_off` (also a board role with no input), `role_unknown` (a task turn without a
  role), `project_not_allowed` (also an unregistered project), `before_enabled`,
  `credential`, `empty_turn`, `no_reply`. `learn status` shows them per project, with `not readable` (what the scanner could not
  collect) counted apart.
- **Credential check**: the text-stream redaction rules, plus an existing `[REDACTED]`, plus the
  secret env values of every registered project (not only the turn's), plus the `credential` mark an
  adapter sets when clipping may have cut the secret out. The pipeline applies it to every source:
  runs, dry runs, `process()` and units sealed earlier. The scanner applies it before it clips and
  publishes.
  - A value is secret when its variable name holds `token`, `key`, `secret`, `passw`, `credential`
    or `_pwd`, does not end in `_url`, `_uri`, `_endpoint`, `_path`, `_file`, `_dir` or `_model`,
    and the value is at least 8 characters. The rule is in
    [textstream.py](../../blast/extract/textstream.py) (`env_secrets`).
  - The env is read at each scan pass and each check, so a change needs no restart.
  - **Limits**: only the values in the env now are known; a rotated-out value is not recognised.
    Otherwise only known formats are found, so it cannot find every secret, and it may skip
    ordinary text that looks like one. Hook and runner capture redact known formats only when they
    publish; the pipeline still checks their turns before any model call.
- **Turn date**: the stages see the local day a turn ended in `turn_metadata`, or `unknown`.
- A call's cost, when the engine reports one, is kept in the unit's `result.json` (`costs`) and on the
  `pipeline` event (`cost_usd`), failed calls included.

### Copies of isolated runs' transcripts

**[DONE]**

An SRT run keeps its session transcript in a temporary scratch that is removed with the run. The
runner copies it out, outside the sandbox, after the process has ended and before `AGENT_FINISHED`
is written ([blast/agents/isolation.py](../../blast/agents/isolation.py), `copy_transcripts`). The
sandbox gets no new read or write grant.

- **Where**: `$BLAST_HOME/transcripts/<project>/<task>/<run id>/`, paths kept: `sessions/…/rollout-*.jsonl`
  (Codex), `projects/…/*.jsonl` (Claude). Nothing else is copied (no login, config or rules).
  A name starting with `.` is a copy still being written; readers skip it.
- **Permissions**: directories 0700, files 0600.
- **Untrusted input**: only regular files with one hard link; no symbolic link is followed at any
  level. At most 64 MB, 10000 entries and 16 levels per run; past a limit nothing is kept.
- **Record**: `AGENT_FINISHED` `transcript_copy` is `{"files": n}` or `{"error": reason}`. A failed
  copy does not change the run's outcome, return code or report.
- **Off**: nothing is copied under `BLAST_CAPTURE=off`.
- **Retention**: 30 days (`TRANSCRIPT_RETENTION_SECONDS`). Expired copies are removed when a run is
  copied and when the server starts.
- **Limit**: a runner killed with SIGKILL (or a machine that loses power) copies nothing.

## Failures, retries and state

**[DONE]**

Code: [blast/pipeline/ledger.py](../../blast/pipeline/ledger.py) · [blast/pipeline/runner.py](../../blast/pipeline/runner.py).

Each `turn.extracted` event is a unit (`ev<event id>`) in the consumer's ledger,
`$BLAST_HOME/pipelines-state/ltm/<consumer>/`: `units.jsonl` (append-only records), `units/`
(each unit's sealed input and the model answers saved so far) and `lock`. A restart resumes each
unit at its first unsaved step, so a saved answer is not asked again. The cursor moves only over
finished units and never back. A unit ends as `done`, `dropped`, `skipped` (with a reason) or
`dead`. Skip reasons: `no_turn_id`, `extractor_mismatch`, `duplicate_turn`, `already_written`,
`empty_turn` (no request and no reply), `no_reply` (a request with an empty or blank transcript),
`input_off`, `project_not_allowed`, `before_enabled`, `credential`.

- Waiting events are all registered before any is run. A consumer with no ledger starts from its
  cursor; with no cursor either, from `--since`, else from the current end of the channel.
- If `gate.md`, `SKILL.md` or `pipeline.yaml` changes before a unit has writer output, the unit starts
  again from the gate with attempts reset. With output saved, only the write is repeated, without
  checking it against a changed form. (The first upgrade to skills changes the digest once, so waiting
  units without output start again.)
- A memory may supersede only memories whose source ended before its turn did (`payload.ended`,
  else when the memory was written); a turn without an end supersedes nothing. So a retried or
  backfilled old turn does not retire newer ones. A replayed write checks this again, and adds a
  supersede link that a crash left out.

- A failed unit waits (30 s, doubling to 30 min) and is tried again.
- A bad model answer counts as an attempt. An engine or related-memory error counts only if that
  engine served another unit before the next attempt. A failed memory write never counts.
  After 3 counted attempts the unit is `dead`.
- Three units failing in a row on one engine open its circuit: one probe at a time. The units
  already tried probe first; once each has failed again, or none is waiting for that engine, a new
  unit probes. So turns the engine always rejects cannot hold the circuit open, though later
  turns wait several backoff rounds first.
  Only the gate and writer in use (and the related-memory lookup) count, so changing `--gate` or
  `--writer` leaves the old engine's circuit behind.
- `blast learn run --once` does not wait for backoff; it prints how many units are waiting.
- `blast learn status [--json]` shows units by state, skips by reason, dead units with their last
  error, and open circuits (of the engine each stage used last). It only reads.
- `blast learn retry <unit>...` or `--all-dead` (with `--consumer` if needed) queues dead units
  again from the gate with attempts reset. A unit that is unknown or not dead is an error, and
  nothing is requeued. Until the pipeline runs them, `status` can show the cursor as caught up
  while the ledger shows them pending; go by the ledger.
- `--dry-run` uses its own ledger and cursor (`<consumer>.dry-run`).
- `--since` / `--from-start` run finished turns again, except those with memories. The others ask
  the models again, which costs money.

## Rollout and rollback

**[DONE]**

Rollout (the server migrates as soon as it restarts on the new code, so do this before merging
or installing):

1. Stop `blast-server` and any `blast learn run`.
2. Back up `$BLAST_HOME/bus/cursors/pipeline.json` and `$BLAST_HOME/events.jsonl`.
3. Install the new code and start the service. The ledger starts from the existing cursor.

Rollback:

1. Stop the service.
2. Back up the same two files again, then install the old code and start it.

The old code reads only the cursor and ignores `pipelines-state/`. It may handle again the turns
past the cursor that the new code already finished, and so write a few extra memories.

## Open questions

**[PARTIAL]**（已接入调度的 Claude 运行，预筛选、保留策略和训练样本仍待实现。）

- [ ] **Per-turn LLM tax.** An earlier (removed) LTM-writes draft wanted no LLM call on ordinary turns; the gate is
  exactly that, one light call per turn. Options: put a mechanical signal scan (error->fix,
  revert, user correction) in front of the gate as a stage 0, or gate per session checkpoint
  instead of per turn. Proposed: a cheap rules prefilter as stage 0, measured on replayed logs.
- [ ] **Bus retention.** Channels grow without bound (a turn event is up to ~40 KB). Rotate by size
  once a consumer's cursor has passed, or keep `extract` as the replayable source of truth?
- [ ] **Gate training data.** `gate.decided` + `memory.written` are labelled examples for a Jev-style
  local decision model; record writer "empty" outcomes as gate false positives.
- **[DONE] Scheduled Claude runs.** The runner wraps supported Claude commands for capture. Opt-out and missing-binary handling are covered by `tests/test_capture_scheduled.py`.
