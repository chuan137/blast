# Agent Runtime refactoring

Status: partly implemented. Runner wiring, opt-in native capture and the
restricted Reviewer launcher are in place; `proxy` remains the default capture.
SRT capability is declared per runtime in
[runtimes.yaml](../../blast/policy/runtimes.yaml), with a read-only role x model
matrix in the CLI and the Settings page.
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

### Policy and enforcement

Permissions have three layers:

1. **Profile files** (`blast/profiles/*.yaml`) declare what a role may do:
   `workspace`, `scratch`, `shell`, `network` and `board_ops`.
2. **The policy module** (`blast.policy`) calls `resolve` once for the role and
   turn. It returns a `PermissionSnapshot`. `resolve_isolation` picks `none` or
   `srt` from declarations, never from a model name.
3. **Adapters** (`blast/agents/runtimes.py`) map the snapshot to each CLI's
   flags, tool lists and instructions.

The default Claude and Codex Reviewer receives only `context`, `refs`, `ref`,
`diff` and `report`, with no memory access. Comment turns also lose `report`.
Role files no longer carry `tools`, `allowed`, `capabilities` or `writes`: the
loader rejects them with a `FleetError` that names the equivalent (see
[fleet-config.md](fleet-config.md)). The board gateway checks the run snapshot.

[The SRT backend](../../blast/agents/isolation.py) accepts only an isolated
policy. It denies reads by default, grants the repository and runtime paths
and restricts communication to the model gateway and the permitted board
socket. Writes depend on the profile (`_write_roots`): a read-only profile
(Explorer, Reviewer) writes scratch only. A writable profile (Implementer,
Tester) writes scratch and the assigned worktree, and `.git` stays in
`denyWrite`. Keep Keychain and process restrictions.
The launcher probes these boundaries before handing control to the worker.
They apply equally to an interactive utility and an inline script without
inspecting command text. Tool visibility alone provides no OS isolation.

Isolation is its own field (`isolation: none | srt` on the item, role or
project). It is never inferred from a model name. The Codex adapter supports
SRT, for read-only and writable roles. The Claude adapter supports SRT for
read-only Explorers only: the gateway speaks the Anthropic Messages wire
(`/v1/messages`) and injects the long-lived `claude setup-token` OAuth token
(`CLAUDE_CODE_OAUTH_TOKEN`). Writable roles and subagents under Claude SRT
are not qualified and are rejected before spawn.
An ordinary Claude session provides no such isolation guarantee.

What each runtime is qualified for is declared in
[runtimes.yaml](../../blast/policy/runtimes.yaml) (`srt: none | read-only |
read-write`, optionally limited to some `profiles`). It is package data: no
project or user fleet overrides it. `srt_refusal(role, runtime)` in
[runtime_sandbox.py](../../blast/policy/runtime_sandbox.py) combines it with the
role's profile; a profile with `commit`/`merge` is refused on every runtime.
Model settings refuse a model whose runtime cannot run an `isolation: srt` role,
and a fleet with such a role and no usable model does not load. These are
configuration checks; the policy engine, the launcher and the runner still check
each run.

### SRT grants

Three optional grants widen the default SRT sandbox. Each needs a class in the
profile and a concrete resource in the project (see
[fleet-config.md](fleet-config.md#sandbox-grants)). A run without the new
fields behaves exactly as before. The grants take effect in `srt_settings`, so
they apply to every SRT runtime alike. Only `--plugin-dir` is Claude-specific.
No grant changes while a run is in progress.

None of these grants gives memory access. Every SRT run has `memory_ops=()`
([engine.py](../../blast/policy/engine.py), lines 184-187): the board gateway
serves no memory, so the `mem` tool is not offered, an Explorer included. See
[memory recall](ltm-freshness.md#recall) for the effect.

- **Skill plugin, read-only.** `role_plugin` builds the role's skills as
  before. Under SRT the launcher copies the result to `<root>/plugin` in the run
  root, outside scratch. The path is in `allowRead` and not in `allowWrite`.
  The Claude adapter passes `--plugin-dir <root>/plugin`; no hook and no
  settings file are passed. A role without skills gets no flag.
- **Extra read-only paths.** The profile's `reads: [<class>]` names classes.
  The project's `sandbox.reads.<class>` lists the paths. `srt_settings` adds
  each path and its git directories (`_git_dirs`) to `allowRead` and
  `denyWrite`. The launch probe checks that each is readable and not writable.
  The prompt lists the paths. A path is refused if it does not exist or
  overlaps `BLAST_HOME`, the user home itself, a login file or the Keychain.
  The overlap check runs both ways: the grant may not contain a protected
  path, and may not lie inside one. A project class that no profile lists is a config error.
- **Kubernetes, read-only.** `network: [model, board, kube]` in the profile and
  `sandbox.kube` in the project enable it. Per run, the host issues a
  short-lived service-account token (`kubectl --context <ctx> -n <ns> create
  token <sa> --duration=<timeout+60s>`). It writes a static kubeconfig into the
  run root: the context's server and CA from the host kubeconfig, plus the
  token. It never copies a user, exec or OIDC section. `KUBECONFIG` points at
  that file, read-only. Each cluster entry carries `proxy-url:
  http://run:<run token>@localhost:<port>`, so `kubectl` sends `Proxy-Authorization:
  Basic` and the gateway checks the run token. The auth gateway tunnels `CONNECT host:443` to the
  allowed API hosts without decrypting; any other `CONNECT` is still refused,
  and those hosts join `allowedDomains`. The configured `kubectl` binary joins
  the `process_exec` allowlist. Read-only access comes from the cluster's
  RBAC, not from the prompt or tool list. A failed token request fails the
  start with a readable error that points at the host login.

Credentials stay out of the sandbox: the host kubeconfig, OAuth tokens and
the issued token never appear in a readable path, run record, board record or
log. `RunResources.record` omits the token, and the permission snapshot holds
classes only.

If a profile declares a class the project lacks, or the project declares a
resource the profile does not request, the start fails and names the missing
side. It never loosens silently and never ignores the declaration. For `kube`:
a role whose profile lists it and a project with no `sandbox.kube` (contexts and
`kubectl`) fails to start and names what is missing. A project `sandbox.kube` that
no profile in the fleet lists is a config error. A role that does not list `kube`
starts as before, with no `KUBECONFIG`, even beside a granted project.

### Retained safety patches

P6 removed the compatibility layer and kept these nine guards (p6-probe §8):

| Guard | Location | Why it stays |
| --- | --- | --- |
| `_srt_enforcement` refuses fields the OS or gateway cannot enforce | `isolation.py` | Never claim isolation that is not enforced |
| Write roots and explicit `.git` `denyWrite` | `_write_roots`, `srt_settings` | P5 measured that without it a worktree's `.git` file can be overwritten or renamed |
| Keychain service denial | `blastDeniedServices`, `srt_run.mjs` | Data Protection Keychain has no file to deny, only mach services |
| `process_exec` allowlist | `LAUNCHER_PROCESSES`, `SHELL_PROCESSES` | Copied binaries cannot run; the launch probe verifies it |
| Gateway-held credentials (`credentials=gateway`) | `isolation.py`, `auth_gateway.py` | The child only sees a short-lived bearer; host `auth.json` stays outside |
| Gateway serves only the snapshot's `board_ops` | `gateway.py` | Out-of-scope operations are rejected |
| No resume, comment or continuation under isolation | `runner.py` | Scratch lives as long as the session; never retry as trusted |
| Refuse start on project read-deny rules | `refuse_project_read_denials` | Scoped read tools cannot apply them |
| `resolve_isolation` conflict raises | `blast.policy` | `none` beside `srt` is an error, never a silent downgrade |

The [SRT grants](#srt-grants) leave all nine in force. `_srt_enforcement`
counts `kube` as enforced only when the gateway and the project's contexts are
both present.

### Temporary elevation

No elevation exists while a run is in progress. A sandboxed run that needs a
wider permission asks through `blast bb ask`. A person approves on the board.
Then the host runs the command, or the item reruns under a wider profile
(t193.219). The approval never changes the running sandbox.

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
- A Copilot run with `tool_surface == "mcp"` needs the scoped `blast` MCP server. When the
  organisation's Copilot policy disables third-party MCP, the CLI emits a `policy`
  `session.warning`, a `blast` `not_configured` status, or a servers list without `blast`
  (`blast` counts as loaded as `name`/`serverName` of a dict or as a plain string)
  (only these structured fields are read). The run ends `mcp_policy_blocked` with a hint to
  switch the role to Claude or Codex (`blast set --project --model reviewer=opus`). The retry
  gate denies the item at once, so the scheduler blocks it; a RETRY runs it again.
  Runs without MCP are unaffected.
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

## Session compaction before resume

A run that is about to resume a Claude session first runs `claude -p "/compact …" --resume <sid>` when the
session's latest measured context is at least `session.compact_ctx_tokens` (default 100000; 0 turns it off).
Comment turns, isolated runs, Codex and Copilot are never compacted. The compaction uses the run's cwd,
environment and model, happens before the board claim, and adds no run; its tokens are recorded as `compact`
on the run's AGENT_STARTED, and its cost falls into that run's cumulative-cost difference. After a success the
session's earlier reads no longer count, and the next run of the item sends its task and materials in full.

Exception: when the planner role's last session context reaches the threshold it opens a fresh session
instead of running `/compact`, so the new session rebuilds task state from the board rather than from a
compacted summary.

Settings: `session.compact` (default on), `session.compact_ctx_tokens`, `session.compact_timeout` (seconds,
default 300), set on the dashboard or with `blast set --server KEY=VALUE`.

Fallback: on a timeout (the process group is killed), a nonzero exit or no `compact_result: success` event, the
failure is logged and the session is resumed unchanged.

## Role permissions across runtimes

An isolated Explorer can use the shell while sending board requests through
MCP. Inferring shell access from the MCP connection gives this worker the
wrong instructions. Compute the run policy once with `resolve` (`blast.policy`) and record
the `PermissionSnapshot` before launch. Adapters build a `view` from it and consume the same decision for tool flags, working directory guidance
and the instructions the model sees.

| Role in the coding fleet | Repository | General shell | Board through the isolated gateway |
| --- | --- | --- | --- |
| Explorer | read | yes | context, refs, ref, diff, report, ask |
| Reviewer | read | no | context, refs, ref, diff, report |
| Implementer | read, write worktree | yes, bounded by the executable allowlist | context, refs, ref, diff, report, ask |
| Tester | read, write worktree | yes, bounded by the executable allowlist | context, refs, ref, diff, report, ask |

- `general_shell` controls command execution. `tool_surface` selects how the
  worker reaches Blast. An MCP tool list can coexist with a shell. With no
  shell, the worker needs scoped repository tools and a way to report.
- A shell starting in scratch needs the absolute checkout path for commands
  such as `git -C <checkout> log`. A Reviewer uses scoped paths and receives
  no shell instructions. Under SRT no role gets `bb test run`: the host runs
  tests (t193.167, a known limit).
- The gateway binds requests to the run and enforces the board verbs.
  Hooks can explain or stop individual tool requests. A missed hook must
  leave filesystem, credential and network isolation intact.
- Check command construction for Claude, Codex and Copilot separately from
  OS enforcement. [runtimes.yaml](../../blast/policy/runtimes.yaml) declares
  what each runtime is qualified for: Codex `read-write`, Claude `read-only`
  for the `explorer` profile only, Copilot and external sessions `none`. It is
  package data, so a project or user fleet cannot override it. An adapter's
  `supports_srt` is true when its declared `srt` is not `none`; `srt_refusal`
  ([runtime_sandbox.py](../../blast/policy/runtime_sandbox.py)) judges each
  role. The launch checks still apply (Claude needs an explicit full model ID
  and macOS). Reject unsupported isolated runs before spawn.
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

- Only fresh Codex items qualify (Explorer, Reviewer, and the writable
  Implementer and Tester). An automatic handoff or
  yield return runs fresh; no session is ever resumed. Reject unsupported
  commands, reply and comment turns, overlapping repo and board roots, or
  missing enforcement. Record actual temporary scratch policy. Never retry as
  trusted.
- The gateway serves `context`, `diff`, `refs`, `ref` and `report`; an Explorer under
  `isolation: srt` also gets `ask` (one `human` child of its own item, `--questions -` read from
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
starts one per run. It serves any Codex run whose `isolation` is `srt`. The
[isolation field](board-messages-events.md#isolated-codex-reviewer), not the
model name, selects isolation. `gateway.env()` gives the child's base URL and bearer
(`BLAST_MODEL_BASE_URL`, `BLAST_MODEL_TOKEN`). The bearer expires after `ttl`,
one hour by default, or when the context exits.

With `network: kube` the gateway also tunnels `CONNECT host:443` for the
project's allowed Kubernetes API hosts. It forwards bytes without decrypting
or inspecting them. Every other `CONNECT` returns 405. The sandbox's only route
to those hosts is this gateway; direct connections stay blocked.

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
Claude is qualified for isolated read-only Explorer runs (`srt: read-only`,
`profiles: [explorer]` in [runtimes.yaml](../../blast/policy/runtimes.yaml));
writable roles and subagents under Claude SRT stay unqualified. Copilot remains
rejected for isolated runs: it is declared `srt: none`. Each adapter's
`supports_srt` reads that declaration.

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
