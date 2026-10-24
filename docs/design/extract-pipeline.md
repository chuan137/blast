# Extractor, two-stage pipeline and event bus

Oct 20, 2026 · @Chuan Miao

## Context

`proxy/logger_proxy.py` + `wrap_agent.sh` showed that an agent's whole session can be captured
at the model-API boundary, with no hooks and for any agent that honours a base-URL variable
(Claude Code, Codex). This turns that capture into a memory source inside the blast lib:

- **Extractor**: the proxy, rebuilt on the standard library, turning raw calls into agent turns.
- **Pipeline**: stage 1, a light model's yes/no gate. Stage 2, a real model writing memories.
- **Event bus**: the interface between them (and anyone else). Append-only channels, served over SSE.

Related: [`ltm-writes-v3.draft.md`](ltm-writes-v3.draft.md) (rubric, categories, `origin="curator"`),
[`blackboard-events.md`](blackboard-events.md) (the server's existing SSE `/api/live`).

## Flow

```mermaid
flowchart LR
  A[agent<br/>claude / codex] -- HTTPS_PROXY + per-run CA / *_BASE_URL --> P[capture proxy<br/>blast wrap]
  P -- bytes unchanged --> U[model API]
  P --> X[Extractor<br/>TurnAssembler]
  X -- turn.extracted --> E[(bus: extract)]
  E --> G{Gate<br/>light model<br/>yes / no}
  G -- no --> R[(bus: pipeline)]
  G -- yes --> W[Writer<br/>real model]
  W --> S[MemorySink<br/>push_event, author=curator]
  W --> R
  G --> R
```

## Event bus (`blast/bus.py`)

- One file per channel, `$BLAST_HOME/bus/<channel>.jsonl`; writers append under `flock`.
- Event: `{id, channel, type, data, source, ts}`. `id` = byte offset just past the event's line:
  unique, increasing, and a resume point by itself (`read(channel, since=id)`); no counter file.
- `LocalBus` reads and writes the files (cross-process: in-process wakeups + 0.2 s polling).
  `RemoteBus` is the same interface over blast-server: `POST /api/bus/<ch>` publishes,
  `GET /api/bus/<ch>` streams SSE (`id:` = event id, `event:` = type, `data:` = event JSON),
  resumes from `Last-Event-ID`, reconnects with backoff.
- Consumers keep a `Cursor` (`bus/cursors/<name>.json`) saved after each event: at-least-once,
  so handlers are idempotent.

## Extractor (`blast/extract`)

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
- `proxy.py` forwards with urllib (env proxies and system CAs apply), asks upstream for
  `identity` encoding, streams the reply back chunk by chunk, then hands the call to the
  extractor. Capture never raises into the proxy.
- `extractor.py` publishes `exchange.captured` per call (with `kind`: main, side_call, stale,
  no_tools) and `turn.extracted` per turn. Turns and exchanges carry the agent's session id
  (Claude Code's header) in `session_id` and the wrapper's in `run_id`, which joins them with
  `session.started` / `session.ended` (the latter lists `agent_session_ids`). It closes
  turns idle for 5 minutes as `incomplete`, and replays logger_proxy logs (`--log` writes the same format).

## Pipeline (`blast/pipeline`)

- `Gate` (prompt `blast/prompts/pipeline/gate.md`): the four-point rubric, "most turns are a no", JSON `{"keep", "reason"}`;
  a bare yes/no is accepted too. Empty turns are dropped without a call. A failed call drops the
  turn by default (`--gate-on-error keep` flips it).
- `Writer` (prompt `blast/prompts/pipeline/writer.md`): the rubric, categories `constraint | decision | postmortem |
  observation`, the gate's reason, and the 5 closest existing memories with ids. Returns at most 3
  memories; `supersedes` is kept only for ids it was shown (no blind supersession).
- `MemorySink`: `push_event(author="curator", payload.origin="curator", event_id=deterministic_learning_id("pipeline:<turn_id>", i), exist_ok=True)`,
  scoped by the turn's project. `JsonlSink` for dry runs.
- Engines: `claude:<model>` (`claude -p`, no tools/MCP/hooks/settings, empty cwd, `BLAST_RUNNER=server`,
  loopback `ANTHROPIC_BASE_URL` dropped so the pipeline never captures itself), `anthropic:<model>`,
  `openai:<model>[@base_url]` (Ollama by default, for a local gate).

## Open questions

- [ ] **Per-turn LLM tax.** ltm-writes-v3 invariant 2 says no LLM call on ordinary turns; the gate is
  exactly that, one light call per turn. Options: put the v3 mechanical signal scan (error->fix,
  revert, user correction) in front of the gate as a stage 0, or gate per session checkpoint
  instead of per turn. Proposed: a cheap rules prefilter as stage 0, measured on replayed logs.
- [ ] **Bus retention.** Channels grow without bound (a turn event is up to ~40 KB). Rotate by size
  once a consumer's cursor has passed, or keep `extract` as the replayable source of truth?
- [ ] **Gate training data.** `gate.decided` + `memory.written` are labelled examples for a Jev-style
  local decision model; record writer "empty" outcomes as gate false positives.
- [ ] **Turns from server-run agents** (reviewer) are not captured because they are not proxied;
  should they be?
