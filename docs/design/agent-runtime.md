# Agent Runtime refactoring

Status: partly implemented. Runner wiring, opt-in native capture and the
restricted Reviewer launcher are in place; `proxy` remains the default capture.
Open verification is noted beside [Runner wiring](#runner-wiring) and the
[delivery gates](#delivery-gates). Baseline `b52a179` contains the experimental macOS Reviewer
pilot, whose Codex home linked host auth.json, whose environment inherited host
variables and whose network policy permitted provider domains. The launcher now
does none of these. Keep trusted behavior unchanged and avoid enabling the pilot
by default.

## Decision

Runner owns process lifetime. Runtime adapters construct commands and decode
native events. A host collector publishes learning, progress and usage. Isolation
owns filesystem and network policy plus two independent per-run services.
The [board gateway](board-messages-events.md#run-gateway-pilot) authorizes
board operations. The auth gateway authorizes model requests. Neither service
needs raw capture, an interception CA or a learning database.

### Admission of an isolated runtime

A successful process start proves little about a role. A candidate qualifies
per role and runtime. A Reviewer result cannot qualify an Explorer with shell
access. Keep the existing fleet defaults until the relevant combination passes
all of the following checks.

| Owner | Decision | Evidence required |
| --- | --- | --- |
| `core/sandbox.py:effective` | Resolve role, mode, shell, tools and board verbs once | The snapshot agrees with the actual tools and model instructions |
| `agents/isolation.py` | Prepare scratch, minimal environment, per-run gateways and process restrictions | A probe in the worker sandbox confirms denied reads, writes, service lookup and direct network access |
| Runtime adapter | Translate the grant to the CLI and decode its events | The actual CLI receives only the intended tools and has no access to a host login |
| Model gateway | Authorize one provider protocol for this run | A local provider sees only an approved model and endpoint. Wrong credentials, wrong destinations and expired runs fail |
| Board gateway | Authorize each operation against the active run | A fresh ref value returns through the CLI and exactly one report belongs to that run |

For Claude, first exercise the Messages protocol against a loopback fixture
with a synthetic credential. This tests the client and MCP path independently
of production authentication. A fixture answering Messages cannot qualify the
existing Responses gateway. Keep endpoint checks and stream validation specific
to each protocol. Never forward a client-selected upstream address or client
credentials. The isolated launcher must also exclude untrusted project hooks
and settings before exposing a production route.

The shortest positive scenario is a Reviewer reading a fixture ref and reporting
its value. The model fixture must see the tool result before issuing the report
request. The test driver cannot submit a report on the worker's behalf. If a
required check fails, keep the combination unavailable and record the first
failed operation separately from untested steps. A missing executable is a
skipped experiment. No production permission follows from a skip.

## Evidence and limits

Three local experiments used Codex CLI 0.177.4 and disposable directories.

1. With an empty CODEX_HOME, configure a custom Responses provider with
   `requires_openai_auth=false`, an env_key containing a throwaway bearer and
   a loopback base URL. A mock POST /v1/responses verified that bearer and
   streamed a random reply. Codex printed the exact reply without auth.json.
2. A host handler rebuilt one fixed request, adding the host access token
   and account header only on the TLS connection to chatgpt.com at
   /backend-api/codex/responses. The subscription rejected gpt-5.4 and
   returned a matching streamed reply with the configured gpt-6.3-astra.
   Model availability and this endpoint can change. No refresh was attempted.
3. In a disposable Blast task, SRT routed HTTP for fixture.test to that
   handler through httpProxyPort. A sandbox script read a board ref, supplied
   synthetic addition code to Codex, checked a tagged verdict and filed one
   REPORT. Probes observed denied host auth and board reads, repo writes and
   two direct TCP connections. The script orchestrated the tools and the host
   rebuilt the prompt. Autonomous tool calls, arbitrary multi-turn forwarding,
   comprehensive isolation and concurrent refresh remain unverified.

### Restricted run verification

Since then, the opt-in real-SRT forwarding test
([test_isolation.py](../../tests/test_isolation.py)) covers three scripted tool
calls and a final reply.

The same file runs Codex 0.178.0 against a local fake model with the code-mode
catalog entry `gpt-6.2-sol`, both ordinary and under SRT:

- `apply_patch` is refused in BLAST_HOME, the run directory and the repository.
- The nested tools hold no `exec_command`, and `agents.enabled=false` removes the
  `collaboration` namespace (`spawn_agent`). `features.multi_agent=false` alone did not.
- One REPORT is filed through the MCP tool. A comment turn files none.
- Under SRT, shells, `env` and `git` cannot start, repository writes and reads of the
  login are refused, and provider domains are unreachable. A fake `codex` makes these
  attempts, because the real one offers no shell to try them with.

[test_real_clis.py](../../tests/test_real_clis.py) runs the real Claude Code 2.1.349 and
Copilot CLI 1.0.117 as Reviewers against a local fake model. Set `BLAST_TEST_CLAUDE` or
`BLAST_TEST_COPILOT` to the executable. Each loads the scoped server, reads the
repository and a ref, is refused a path outside the repository and files one REPORT.
Neither has a shell tool or its own read tools; Claude also has no `Write`.

Limits that remain:

- An ordinary Codex run restricts tools only. Reads (`view_image` among them),
  network and the login are not confined. SRT is the OS boundary.
- Codex roles with a general shell (explorer, chair, discussant) keep BLAST_HOME
  writable and can bypass the CLI checks. Sub-agents of those runs are not verified.
- Claude and Copilot without a shell are restricted by their own tool lists only.
  Their processes, networks and logins are not confined.
- Copilot with a shell takes only its board, memory and code allow list from the
  policy. Its other limits are recorded as `none`.
- A Codex director's tools carry no `commit`, `merge` or `test run`.
- Real subscription models, other CLI versions and comment turns of the real Claude
  and Copilot CLIs are untested.

Reproduce with synthetic fixtures and a local fake upstream by default.
Keep live subscription tests separate and opt-in. Never include a real
credential, personal transcript or raw host environment in fixtures.

## Process and event contracts

Split the current proxy_capture switch into independent choices for command
wrapping, progress, event decoding and usage recovery. Preserve the current
result parser for runtimes without streaming. Drain stdout and stderr together
with bounded buffers, preserving partial lines across reads. Stream Claude
structured output and Codex exec JSONL. Own exactly one reader per pipe.
Keep exit status, resume, timeouts, process-group cancellation and final result
semantics. Flush observed usage on interruption. A slow or failed collector
must not block pipe draining. Stop observers before scratch cleanup.

Interactive capture is opt-in. Hooks identify the session and transcript.
Read only approved session files, track offsets across resume and rotation,
and tolerate incomplete lines and format changes. Preserve BLAST_NO_CAPTURE.
For isolated runs consume the pipe and host assignment metadata. Treat
child text as untrusted. Bind project, task, item and run identity on the host.
Redact and truncate before persistence. Keep isolated learning disabled until
the provenance and filtering tests pass.

| Output | Compatibility and acceptance |
| --- | --- |
| turn.extracted | Preserve stable turn_id across replay, agent session_id, run_id, agent, project, cwd, task, item, ended, user, transcript, tools, tool_errors, incomplete and parent_task. Check extractor selection in Pipeline.wants. Preserve failure and recovery context and subagent attribution. |
| Usage | Record model, session, run, observation time, native event identity and input, output, cache read and cache write counts where available. Deduplicate event sources and convert cumulative snapshots to deltas per session. Mark missing data and estimates explicitly. |
| Progress | Keep the Claude sidecar working independently of capture. Avoid duplicate notes when streaming. Buddy continues to consume board and Git signals. |

Compare sanitized paired fixtures against legacy capture, including queued
prompts, tool failures, subagents, resume and interrupted runs. Count missing
and duplicate turns and compare token totals by model. Shadow results must
never feed the live writer twice. Verify dashboard live estimates, killed-run
recovery and orphan reconciliation before replacing proxycost. Retain the old
reader for historical audit and replay. Switch defaults independently and
keep a capture rollback path until differences are documented and accepted.

### Usage records

[usage.py](../../blast/agents/usage.py) reads native `usage.observed` and proxy
`exchange.captured` records of a session and counts each model reply once, by its
native event id. Proxy records written before `message_id` cannot be matched;
where native-only records of the same model share their window, the larger side
counts and the usage is marked estimated. Native records are also found by
`project` and `run_id`, so the adapter's `Identity.run_id` must be the run's
AGENT_STARTED id (`BLAST_RUN_ID`): a new Codex run has no thread id at its start.
Cost recovery for live, killed and orphaned runs reads through it.

### Runner wiring

[collect.py](../../blast/agents/collect.py) picks a run's capture from
`BLAST_CAPTURE`: `proxy` (default, unchanged behaviour), `native` or `off`.
The sandbox mode is chosen separately. In `native` the runner streams the
process's events, publishes usage as observed and the turns once at the end,
marked `collector: "runner"`, which the pipeline always reads. An isolated run
publishes usage only. There is no shadow mode: a run has one capture. Parity
with proxy capture on real sessions is not yet measured, so the default stays
`proxy`.

### Paired synthetic comparison

[test_capture_parity.py](../../tests/test_capture_parity.py) renders one
hand-written session both as proxy exchanges (`textstream` turns) and as native
records. Turns are matched by prompt. Token totals are by model and kind, each
reply once.

| Session | Turns, proxy / native | Missing | Duplicate | Tokens by model |
| --- | --- | --- | --- | --- |
| tool failure | 1 / 1 | 0 | 0 | equal |
| subagent | 2 / 2 | 0 | 0 | equal |
| queued prompt (transcript) | 2 / 2 | 0 | 0 | equal |
| resume | 1 / 1 | 0 | 0 | equal |
| interrupted | 1 / 1 | 0 | 0 | equal |
| retried request | 1 / 1 | 0 | 0 | equal |

Tool counts, failed calls, `incomplete` and `parent_task` also match; transcript
text is not compared. The pairs are synthetic: they show the two readers agree on
equivalent input, not that Claude Code writes equivalent input. Model calls it
does not report on its stream (side calls, for example) and whether the text
stream reader keeps turns of real `claude -p` requests are not measured.

## Role permissions across runtimes

An isolated Explorer can use the shell while sending board requests through
MCP. Inferring shell access from the MCP connection gives this worker the
wrong instructions. Compute the run policy once in
[effective](../../blast/core/sandbox.py) and record it before launch.
Adapters consume the same decision for tool flags, working directory guidance
and the instructions the model sees.

| Role in the coding fleet | Repository | General shell | Board through the isolated gateway |
| --- | --- | --- | --- |
| Explorer | read | yes | context, refs, ref, diff, report, ask |
| Reviewer | read | no | context, refs, ref, diff, report |

- `general_shell` controls command execution. `tool_surface` selects how the
  worker reaches Blast. An MCP tool list can coexist with a shell. With no
  shell, the worker needs scoped repository tools and a way to report.
- A shell starting in scratch needs the absolute checkout path for commands
  such as `git -C <checkout> log`. A Reviewer uses scoped paths and receives
  no shell instructions. Neither role gets `bb test run`.
- The gateway binds requests to the run and enforces the board verbs.
  Hooks can explain or stop individual tool requests. A missed hook must
  leave filesystem, credential and network isolation intact.
- Check command construction for Claude, Codex and Copilot separately from
  OS enforcement. Only the Codex SRT pilot currently qualifies for the
  isolated launch below. Reject unsupported isolated runs before spawn.
  Evidence for a new adapter must include a real sandbox run with synthetic
  credentials, a denied write, a refused network connection and a successful
  authorized report. Never infer isolation from a prompt or a CLI flag.

### PreToolUse evidence and approval limits

The [offline fixtures](../../tests/test_pretool_hooks.py) exercise the existing
Buddy guard with inert strings. They do not install a worker hook.

| Input | Guard result | Runtime evidence |
| --- | --- | --- |
| Claude-shaped Bash event | Allows the sample Git log, rejects push and inline Python and Bash | Synthetic |
| Codex Bash event | Same command field | Real Codex 0.178.0 in the isolated Explorer fixture |
| Copilot camelCase event | Needs a field adapter before the guard can distinguish commands | Synthetic |
| Command supplied as an argv list | Unsupported by this guard | Synthetic |

Run [the Codex probe](../../tests/test_codex_hook_probe.py) with
`BLAST_TEST_CODEX` and `BLAST_TEST_SRT` set to the executables. A local
model requests a harmless marker. Exit 2 and a structured deny suppress
the marker. Exit 1, non-JSON text on success, a timeout and a structured
ask all let it run under the unattended settings. These are observations
for that version. Recheck them when upgrading.

Keep worker approvals disabled. The Inbox currently grants external ref
reads bound to a live run, resource and content digest. It does not approve
a command. An operation requiring approval needs an enforcing gateway
that withholds execution until an authenticated decision covers the exact
run and invocation. A pending decision or failed hook cannot grant access.
Raw shell access cannot provide that guarantee for the same operation.

## Restricted Reviewer contract

- Only fresh read-only Codex Reviewer items qualify. An automatic handoff or
  yield return runs fresh; no session is ever resumed. Reject unsupported
  commands, reply and comment turns, overlapping repo and board roots, or
  missing enforcement. Record actual temporary scratch policy. Never retry as
  trusted.
- The gateway serves `context`, `diff`, `refs`, `ref` and `report`; an Explorer under
  `codex-srt` also gets `ask` (one `human` child of its own item, `--questions -` read from
  stdin). Not served: `yield`, `show`, `ls`, `--todos`, `--output-fields`. After an ask the item
  resumes in a new session.
- Build a minimal child environment and empty per-run CODEX_HOME without
  creating a credential link. Restrict host credential, unrelated home and
  board reads. Grant only required runtime and repo reads, scratch writes,
  the board socket and the local model gateway. Probe before execution.
- Bind a short-lived bearer to one run. Validate method, destination, path,
  size and model. Reject CONNECT, redirects and arbitrary upstreams. Construct
  outbound headers on the host. Strip client credentials. Stream responses
  with cancellation and timeouts. Never log tokens or forward host errors
  containing secrets. Tear down access at run end.
- Start with read-only managed login access. On 401 re-read once for an
  externally updated login before any response bytes have been delivered.
  Fail clearly if unchanged. Do not rotate or write shared refresh tokens.
  Test concurrent stale credentials with a fake provider. Automatic refresh
  requires a supported owner that coordinates with other Codex clients.
  No implicit paid API fallback.

Credential access differs by party:

- Tests use only synthetic logins and a local fake upstream. They do not read
  host credentials.
- The sandboxed Reviewer cannot read host credentials. For model access it gets
  only a run-specific bearer.
- The host auth proxy is designed to read the host managed login, read-only
  (`auth.json` under the project or host `CODEX_HOME`, default
  `~/.codex/auth.json`). It reads it at launch and for each request. On 401 it
  re-reads at most once. It never writes, refreshes or rotates it.

### Auth gateway

[auth_gateway.py](../../blast/agents/auth_gateway.py) implements the model side as
`with run_auth_gateway(run_id, codex_credentials(path), models=[...]) as gateway`.
The [isolated Reviewer launcher](board-messages-events.md#run-gateway-pilot)
starts one per run. It serves a `codex-srt:<model>` Reviewer and an Explorer whose project override declares that model (see `.blast/roles/explorer/role.yaml`). The model name alone
[selects isolation](board-messages-events.md#isolated-codex-reviewer). `gateway.env()` gives the child's base URL and bearer
(`BLAST_MODEL_BASE_URL`, `BLAST_MODEL_TOKEN`). The bearer expires after `ttl`,
one hour by default, or when the context exits.

The stream is rebuilt event by event. An error event is replaced by a generic
`response.failed` that keeps only a known error code, and the stream ends.

It connects to the upstream directly and ignores host `HTTPS_PROXY`. Some
successful Codex responses omit `Content-Type`. In that case the gateway waits
for a complete SSE event with a valid JSON event type, bounded by the event size
limit, before sending a success status. An explicit non-SSE media type fails.

### Candidate runtime probes on macOS

Run `python -m pytest -q -rx tests/test_runtime_smoke.py` with
`BLAST_TEST_SRT` and the executable paths in `BLAST_TEST_CLAUDE`,
`BLAST_TEST_COPILOT` and `BLAST_TEST_CODEX`. An unset path skips that
candidate. The synthetic Reviewer uses the production launch probe,
a local model stub and a run gateway. Only the fixture calls the board
through MCP. Each candidate gets a clean environment and runs `--version`.

| Candidate | Observed result | Remaining gate |
| --- | --- | --- |
| Codex 0.178.0 | Starts | Real model-stub and reporting tests live in `tests/test_isolation.py` |
| Claude 2.1.352 | Starts | Verify local model routing, session files, scoped tools and an authorized report from Claude |
| Copilot 1.0.117 npm loader | Denied reading OpenSSL configuration | Recheck packaging before model integration |
| Copilot 1.0.117 native | Denied extracting the browser plugin's MCP configuration in scratch | Verify a supported startup mode without relaxing file protections |

The two Copilot failures are reported as expected failures only for the
known diagnostics. Candidate startup alone cannot enable isolated routing.
Both Claude and Copilot remain rejected by `effective` for isolated runs.

## Delivery gates

1. Measure native coverage and freeze fixtures. Separate runtime capabilities
   and test cancellation, malformed output, resume and backpressure.
2. Develop native collection and restricted authentication independently.
   Keep the shared runner edits under one owner. Test each path separately.
3. Run real SRT against synthetic projects with a local Responses fixture.
   Require Codex to choose tools, read refs and submit exactly one valid
   REPORT or BLOCKED. Verify stale bearer rejection, concurrent run separation,
   failed probes, credential denial, cleanup and absence of secrets in logs.
   Not yet tested: isolation of concurrent runs under real SRT. Run separation
   is checked only at the auth gateway, against a local fake upstream
   (`tests/test_auth_gateway.py::test_runs_do_not_share_credentials`).
4. Retire live MITM only after capture parity and cost recovery are verified.
   Keep blast wrap as an opt-in compatibility entry point. Roll back capture
   independently. Disable restricted launches if isolation fails.
