# Board: messages and events in one log

**[DONE]**

代码依据：[blast/core/blackboard.py](../../blast/core/blackboard.py) · [blast/core/settings.py](../../blast/core/settings.py)。

Status: accepted 2026-11-07. The code reads only the current shapes; boards of an earlier generation are archived, and a task carried across is converted once ([projects.md](projects.md) §4.11).

## Problem

A task's `board.jsonl` mixes what agents and people *say* (REPORT, ...) with runtime
bookkeeping (AGENT_STARTED/FINISHED, STEP_START) and task metadata changes (TAG_TASK,
EXTEND_BUDGET). All share one id counter, so `bb show` (which hides bookkeeping) shows
gaps (t1.2, t1.4, t1.6 ...), STEP_START prints as an empty message, and readers filter
by hard-coded action lists (`RUN_ACTIONS` in engine.py and dashboard.py).

Whether a task runs was decided by two fields: `status` on the board (`EXPLORING` or a closing)
and `run` in `settings.json`. They contradicted each other: a task closed `BUDGET_LIMITED` still
said `run: running`, `set --run running` changed nothing, and no command could reopen it.

## Design

**[DONE]**

One file per task, `projects/<id>/tasks/t<n>/board.jsonl`, append-only, one lock per task, file order = the task's order (projects.md §3).
Every record has a `kind`:

| kind    | what                                       | id series      |
|---------|--------------------------------------------|----------------|
| `msg`   | something an agent or person said/decided  | `t1.1, t1.2 …` (no gaps) |
| `event` | runtime bookkeeping and task metadata      | `t1#1, t1#2 …` |

Both series are per task and independent. The id field is `id` (replaces `entry_id`).

### Messages (`kind: "msg"`)

**[DONE]**

REPORT, BLOCKED, YIELD, HUMAN_REPLY, CHECKPOINT, RESOLVE_TASK (carries the `outcome` and the conclusion; Task state and settings below), and the
work-item messages ITEM, DROP, RETRY, WAKE, DELEGATE and PROGRESS (the set is `MESSAGE_ACTIONS` in `blast/core/common.py`).

Each director instruction and autonomous wake writes one top-level `ITEM` with a role-scoped key such as
`planner@3`. The user instruction itself is the Markdown `input_prompt`, with attribution in `author`
and `why = {kind: "message", fresh, via?, reply_to?, side?}`. A structured close uses `side: "close"`.
The ITEM id is the message id returned by the API and recorded in the run's `work.from`. Worker replies,
comments and discussions still use `HUMAN_REPLY`. Historical singleton director `HUMAN_REPLY` and
`WAKE` records replay in place.

An autonomous turn records its context under `why` including `basis_id`, blocked items, dead ends,
challenges and guide requests where applicable. A mandatory budget turn has `final: true`. The task
write lock protects number allocation, duplicate basis detection, admission and closure. An obsolete
proposal writes nothing. See [the queue and close rules](interactive-planner.md).

`why.kind` is `start`, `drained`, `stuck` or `over_budget`, and `guidance` for worker guide requests, from
`on_idle`; `route_stop` from `on_route_stop` (a branch stopped while the task still runs, `basis_id` the
stop's record); or `thread_reply` (with `scope`: the thread root's key) when a person replies on a `role: None`
thread root of a directed task, so the director's answer and the steps it adds with that `parent` stay in
the thread. A `role: None` thread root stays open across such stops, closes only once a child chose
`next: "done"` and no stop is left unrouted, and reopens when a new non-staged child is added under it
([branch-routing-and-waterfall.md](branch-routing-and-waterfall.md#subthread-lifecycle)).
The turn-based kinds (PROPOSE, SPIKE_RESULT, CRITIQUE, DECIDER_CHECK, COMPACT_SUMMARY), the
ASK / APPROVE / RESOLVE / HOLD / RELEASE records and the TASK_SETTINGS and HARNESS_STEP events are
not written and not read: `new_record` refuses them and no reader folds them.
Required: `id`, `task`, `kind`, `action`, `author`, `timestamp`. Messages that carry an outcome or note (`REPORT`, `RESOLVE_TASK`, `BLOCKED`, `HUMAN_REPLY`, `DROP`, `CHECKPOINT`, `YIELD`) carry a structured `summary: {"title": str, "points": List[str]}` (`title` required single-line headline; `points` optional list of bullet points, default `[]`). `ITEM` carries `input_prompt`, optional `input_form`, `output_form` and `refs`, plus optional top-level `why` on director items (no `payload`). The [typed reference contract](projects.md#typed-refs) applies to these records. Links (`TASK_UPDATED.changes.links`) remain task-to-task scheduling edges (`{"type": "blocks"|..., "task": id}`).

### Events (`kind: "event"`)

**[DONE]**

| action          | meaning |
|-----------------|---------|
| `TASK_CREATED`  | replaces DECLARE_TASK: `title`, `goal`, `constraints`, `tags`, `author`, and a copy of the starting settings (`run`, `max_cost_usd`, ...); optional `summary` (`{"title", "points"}`), `refs`, `metadata` |
| `TASK_UPDATED`  | a change: `changes` = `{field: new value}` over `title`, `goal`, `constraints`, `tags`, or a copy of a settings change (`run` and the knobs); optional `reason` |
| `AGENT_STARTED` | runner started a process (`role`, `pid`, `cwd`, `session_id`, ...) |
| `AGENT_FINISHED`| runner process ended (`started` = event id of its AGENT_STARTED, `outcome`) |
| `ITEM_UPDATED`  | where a work item is now: `item`, `changes` = {field: new value, `null` clears}, `author`, optional `cause` = the record that caused it ([item-state.md](item-state.md)). Not shown in the thread or by `bb show --all` |

Required: `id`, `task`, `kind`, `action`, `timestamp`; per-action fields validated on write
(`blast.core.common.new_record`, which also refuses a message written as an event and the
other way round). Runtime events are rendered from their fields. A task declaration can also carry an optional `summary`
(`blast.core.event_text`).

`effective()` ([sandbox.py](../../blast/core/sandbox.py)) is the one place that decides
a run's permissions, from the pinned Fleet role, the turn, the runtime and whether it is
isolated. The runtime adapters translate that policy. The runner records it as
`AGENT_STARTED.sandbox_policy`, with `enforcement` naming what holds each field.
A comment turn always gets the comment policy, even when resuming a writer's session.

In the coding fleet the **restricted roles**, those without a general shell, are the
Reviewer, the planner (director) and every comment turn. The implementer, tester,
explorer, chair and discussant keep a shell, so nothing below confines their shell.

| Turn (Claude, Copilot, Codex with a shell) | Board reads | Additional board commands |
| --- | --- | --- |
| Comment | show, context, ref, refs, diff, ls | none |
| Worker | show, context, ref, refs, diff, ls | report, ask, yield |
| Workspace writer | show, context, ref, refs, diff, ls | report, ask, yield, test run |
| Director | show, context, ref, refs, diff, ls | report, ask, yield, commit, merge |

`effective()` sets `tool_surface=mcp` on every run without a general shell, decided after
the role's own lists. The Claude, Codex and Copilot adapters then start the scoped tools of
[tools_mcp.py](../../blast/agents/tools_mcp.py), one process per run, and tell the model that
`blast ...` commands are tool calls:

| Runtime | Server | Shell | Rules |
| --- | --- | --- | --- |
| Claude | `--mcp-config` inline, beside `--strict-mcp-config` | `Bash` is not in `--tools` | `mcp__blast__<tool>`, one argument each |
| Codex | `-c mcp_servers.blast=` | shell features off | the server's tool list |
| Copilot | `--additional-mcp-config` | `bash` is not in `--available-tools` | `blast(<tool>)` |

A Claude role's own `tools`/`allowed` that leave no shell lose their `Bash` rules to these
tools, and `board_ops`, `memory_ops` and `code_tool` keep only what a `blast` rule of the lists
allowed with any arguments: an exact rule such as `Bash(blast bb report)`, or a narrower one
such as `Bash(blast bb report --form:*)`, grants nothing. A list that grants any other `Bash` command keeps the shell and its rules.

A run that has no shell and writes nothing also loses the runtime's own read tools (Claude's
`Read`, `Grep`, `Glob`; Copilot's `view`, `grep`, `glob`), so repository reads pass the path
checks of the scoped tools. A Claude role's lists map one to one: `Read` to `read`, `Grep` to
`search`, `Glob` to `glob`. Without `glob`, `read` lists no directory.

A Claude start is refused when the lists leave no shell but grant what the scoped tools cannot
hold to: writing, `Edit`, `Write`, `MultiEdit`, `NotebookEdit`, `NotebookRead` or `LSP`, or a
read limited to paths such as `Read(./docs/**)`.

| Scoped tool | Policy field | Limit |
| --- | --- | --- |
| `read`, `search`, `glob` | `workspace_read` | paths resolve inside the repository, links included; `search` is a Python regex with result and size caps |
| `git` | `code_tool` | the `blast code` allow list (`log`, `show`, `blame`, `diff`, `grep`); `diff` paths stay inside the repository; `--format`/`--pretty` take a built-in name or a string without `%G` placeholders, so no signature verifier runs |
| `board` | `board_ops` | listed verbs and arguments; no `@file` |
| `mem` | `memory_ops` | `mem query` |

`search` and `glob` do not walk `.git`, `.venv`, `.worktrees`, `node_modules` or
`__pycache__`. A Reviewer without a shell has the same narrow set on Claude and Codex,
`TOOL_BOARD_OPS`, decided once in `effective()`:

| Turn without a shell | Board commands | Memory, git |
| --- | --- | --- |
| Reviewer, Claude or Codex (comment turns too, without report) | context, refs, ref, diff, report | none |
| Comment turn of another role | show, context, ref, refs, diff, ls | mem query |
| Director | report, ask, yield and the six reads; no commit or merge | mem query, git |

The Reviewer has no `ask`, `yield`, `show`, `ls` or memory on either runtime, and a comment
turn never widens it. A Claude role whose own `tools`/`allowed` lists grant more keeps that
explicit grant; Codex ignores those lists. Other roles can use `mem query`. The CLI checks `bb` and `mem`
operations, reads included, against the active run's snapshot when `BLAST_RUN_ID` is
present. Existing command and item checks still apply. Interactive calls and older runs
without snapshots retain their existing command rules. These checks cover CLI operations
only: a run with a shell can change its environment or edit board files directly.

Claude tool defaults derive from the same policy. Explicit Fleet tool overrides still
replace them on ordinary turns, and `claude_tools` / `claude_allowed` record the result.

#### Permission mapping

The value in each cell is what enforces the field, as recorded in `enforcement`:
`os` (the SRT profile), `gateway` (the board or model gateway), `tool` (the runtime's own
restriction), `cli` (the blast CLI's check) or `none`.

| Field | `codex-srt` | Codex, no shell | Codex with a shell | Claude | Copilot |
| --- | --- | --- | --- | --- | --- |
| `workspace_read` | os: repository, git directories, runtime paths | none | none | none | none |
| `workspace_write` (false) | os | tool: `read-only` sandbox | tool: repository outside the writable roots | tool without a shell, else none | tool without a shell, else none |
| `general_shell` | os: executable allowlist; a shell (true) only with the `shell` process class, no workspace or git write | tool: `shell_tool`, `unified_exec`, sub-agents off | (true) | tool: no Bash | tool: no `bash` |
| `scratch_write` | os: SRT scratch only | (false) tool: `read-only` sandbox | none | none | none |
| `git_metadata_write` (false) | os | tool | none | tool without a shell, else none | tool without a shell, else none |
| `blast_home` | os: no access | tool: no writable root | none: the home is a writable root | none | none |
| `board_ops` | gateway | cli, through the MCP tool list | cli | cli, through the MCP tool list or the Bash allow list | cli, through the MCP tool list or `--allow-tool` |
| `memory_ops` | gateway: none served (narrowed to none) | cli | cli | cli | cli |
| `external_refs` | gateway | cli | cli | cli | cli |
| `code_tool` | os (false) | tool (false), none (true) | tool or none | tool without a shell, else none | tool without a shell, else none |
| `process_exec` | os: launcher classes, plus `shell`, `coreutils`, `git` as real paths for a shell; never `any`, curl, nc, ssh, open, osascript, launchctl, sudo, security | none | none | none | none |
| `network` | os, through two gateways | none | none | none | none |
| `credentials` | gateway: run bearer | none | none | none | none |
| `keychain` | os | none | none | none | none |

Codex's `read-only` and `workspace-write` sandboxes restrict the model's tools, not the
Codex process, the MCP server or hooks. That is why they count as `tool`.

Only the `codex-srt` column is operating-system enforcement. Under SRT the fields become
these settings (`srt_settings` in [isolation.py](../../blast/agents/isolation.py)):

| Field | SRT setting |
| --- | --- |
| `workspace_read` | the repository and git directories join `filesystem.allowRead`; `/` is denied |
| `workspace_write`, `git_metadata_write`, `blast_home` | BLAST_HOME, repository and git directories in `filesystem.denyWrite` |
| `scratch_write` | `filesystem.allowWrite` holds the scratch only |
| `process_exec`, `general_shell` | Seatbelt `process-exec` allowlist |
| `network` | the model gateway's port and the board socket |
| `keychain` | Seatbelt `mach-lookup` denial of the security services |

Limits that remain outside SRT:

- An Explorer reaches `codex-srt` only through a project override
  (`.blast/roles/explorer/role.yaml` with `models` naming `codex-srt:<model>`). The built-in
  Explorer and the global defaults are unchanged. Under SRT it has a shell bounded by the
  executable allowlist, no write to the repository or git directories, and the board only
  through the gateway verbs (`context`, `diff`, `refs`, `ref`, `report`, `ask`); `yield`,
  `show`, `ls` and memory are not available (`board_ops` narrowed, `memory_ops` none).
  `ask` creates one `human` child of the run's own item in the current task (the server builds
  the child; the request takes only `question` and `questions`). `--todos`, `--output-fields`,
  `--author`, a different `--task`/`--item` and `@file` text are refused by the client. After an
  ask the run ends and the answer resumes the item in a new session, because an isolated run is
  never resumed. `sandbox.GATEWAY_BOARD_OPS` is the single list; `gateway.OPS` is tested to match it.
  Sub-agents are off under SRT.
- Remaining limits of that Explorer:
  - Repository files, ignored ones included, can be read and sent out through the model
    gateway. Report text is not checked.
  - `osascript` runs and `launchservicesd` is reachable by mach lookup; only the allowlist
    keeps them from being used. `open` and application control fail without a policy denial.
  - Each allowed binary keeps all its features. Signals to other processes of the same user,
    sub-agent inheritance of the sandbox, and `workspace_write` with a shell are not verified.
    `git config --global` in scratch is not determined.
  - Forks and resources (CPU, memory, processes) have no quota.
  - The model name must be explicit (`codex-srt:<model>`); bare `codex-srt` is rejected.
  - Comment turns and warm start are not available under isolation.
  - The real `gpt-6.2-sol` catalog is not covered by the automated tests.

- The read tools of a run with a shell are not confined to the repository by Blast. The path
  checks apply to the scoped tools only. A restricted Claude run refuses to start when the project's
  `.claude/settings.json` has a `Read`-type deny rule, since the scoped tools cannot apply it.
- Claude and Copilot lack the shell, write and native read tools only because the CLI's own
  tool list leaves them out. The CLI process, its network and its login are not confined.
- The scoped tools' server runs outside any model sandbox except under SRT. Its own path
  and argument checks are the only limit.
- A role with a shell can edit board files and get around every `cli` entry.

[agent-runtime.md](agent-runtime.md#restricted-run-verification) lists what has been run
against the real CLIs.

For every Claude run `effective()` also decides the final lists: with role or project skills
to load it offers `Skill`, and it never allows a bare `Skill` rule. The adapter passes the
lists through.

Before any of this, `effective()` splits each list entry as Claude does, at commas and
spaces outside parentheses. `Skill`, `Skill()`, `Skill(*)` and `Skill(:*)` are then
removed from the allowed rules; a qualified rule such as `Skill(name)` stays. A run whose
entry is unbalanced, or reads two ways, does not start. Neither does a run with a rule that
is not `Tool`, `Tool(argument)` or `mcp__server__tool`, or that holds a quote or a control
character.

A role's own `tools`/`allowed` lists apply to Claude's normal turns only. `effective()`
resolves them, and the command and the snapshot (`claude_tools`, `claude_allowed`) read
the same result. `general_shell`, `workspace_write`, `workspace_read` and `code_tool` then
describe what the lists grant: any Bash rule other than `blast bb`, `blast mem` or
`blast code` counts as a general shell. `board_ops` and `memory_ops` change only when no
shell is left, as above.
Comment turns, Codex and Copilot ignore these lists, but a malformed rule in them refuses
every start.

An isolated start is also refused when `blast_home` carries any read or write grant, or
when `workspace_read` is off and a runtime path overlaps the repository.

#### Isolated Codex Reviewer

The runner picks each scheduled run's isolation from its effective model. There
is no configuration file. A `$BLAST_HOME/sandbox.json` left from an earlier
version is ignored.

| Model | Run |
| --- | --- |
| `codex-srt:<model>` | isolated by SRT (Reviewer items; the Explorer only where a project's `.blast/roles/explorer/role.yaml` declares it) |
| anything else | trusted: not isolated; see the mapping above |

Trusted refers to the recorded `blast_home` mode. A trusted Codex run without a
shell still gets no direct write to the home. Project
settings offer the Reviewer `codex-srt:gpt-6.2-sol` and
`codex-srt:gpt-6.2-astra`. An isolated run has no direct home access. Only the
gateway handles its board requests. Manual CLI calls and the separate Buddy
process are not affected.

The runner records relative paths under `sandbox_policy.blast_home`. The home
root is `.`, and an isolated run records empty grants.

#### Run gateway pilot

The [gateway](../../blast/agents/gateway.py) is available to a launcher as
`with run_gateway(engine, task, run_id) as env`. It serves one run on a temporary
Unix socket. Keep the context open for the child's lifetime. Pass its two environment
variables only to the child, allow only that socket in the sandbox, and keep the token
out of command lines, logs, recorded prompts and persistent settings. The token grants
the allowed actions to **any** holder with socket access, including child tools.

The CLI forwards requests before opening a local engine. The gateway checks the token,
project, task, item, active run and recorded board operations on every request.
It uses the recorded author. Report validation and the final active-run check happen
in the engine. Once the run records either REPORT or BLOCKED for the item, the gateway rejects both kinds of submission for the rest of that run.
After a lost response, check the board for the recorded report before retrying.

Supported commands are `bb refs [FILE]`, `bb ref refs/<task>/<file>` and worker
`bb report` with summary, points, fields, form JSON or a form document on stdin.
Workers can also use `bb report --blocked REASON` with optional points.
Report JSON returns the task and message ID. Each JSON request and response is
limited to 1 MiB. The server accepts structured values only. It never interprets
a client's text as a command or a host file argument. Successful ref accesses
contribute to the same run context as local CLI reads.

The gateway does not support show, ask, yield, memory or director operations.
Codex runs without a general shell (the Reviewer, a director, every comment turn)
disable the shell tools and sub-agents, run in the `read-only` sandbox and use a
required stdio MCP server for repository reads and the board commands above. The
server is pre-approved, because `approval_policy=never` otherwise refuses a writing
tool. It runs outside Codex's sandbox, so `report` needs no writable home. Reviewer
comment turns cannot report. With SRT the same board calls go through the socket.
On macOS with SRT, the runner starts an isolated run only for a fresh Codex
Reviewer item with a read-only workspace. It rejects comments, continuations
and unsupported roles without falling back to trusted execution. The failed
start has no child process, and its finish event explains the error.

The [launcher](../../blast/agents/isolation.py) requires an explicit model
(`codex-srt:<model>`) and a ChatGPT login in the host's Codex `auth.json`. It refuses
to start when the repository, its git directories or a runtime directory overlaps
BLAST_HOME, holds the login or holds the user's home.

- **Files:** everything is unreadable except system paths, the Python and Codex
  installs, the blast package, the repository with its git directories and a
  temporary scratch under `/tmp/blast-review-*`. Only the
  scratch is writable. It holds HOME and an empty CODEX_HOME with no login link.
- **Environment:** built from nothing. Host variables and the project's `env` are
  not inherited.
- **Network:** the board socket and the run's [auth gateway](agent-runtime.md#auth-gateway).
  Provider domains are not reachable.
- **Processes:** the launcher runs the probe directly inside Seatbelt. The
  executable allowlist contains Python for the probe and MCP, Codex and its
  installed code-mode and exec helpers. Shells and arbitrary commands cannot
  start there. The probe checks that direct shell execution fails before
  handing control to Codex. Ordinary Codex runs lack this outer restriction:
  their shell and write limits are Codex's own.
- **Probe:** the same SRT invocation checks these limits before starting Codex.
  A failed check ends the run.

The run records the scratch path and `blast-auth.test` as the only destination.

SRT always allows the macOS security services, which hand out Keychain items,
and has no option to deny them. The launcher therefore builds the profile with
SRT's library ([srt_run.mjs](../../blast/agents/srt_run.mjs), needs `node`) and
appends a denial for `com.apple.SecurityServer` and `com.apple.securityd.xpc`.
The probe requires both lookups to be refused and both Keychain directories to be
unreadable. An unrecognised profile ends the run. This relies on SRT internals
and has been checked with SRT 0.0.83.

Set `BLAST_TEST_SRT` to the absolute SRT executable path on macOS and run
`pytest tests/test_isolation.py`. Add `BLAST_TEST_CODEX` to run a real Codex
against a local fake model. Both use synthetic logins and projects.

#### Permission requests in the gateway pilot

For a single file in another task of the same project a gateway worker can use
`blast bb ref refs/t45/plan.md --reason "Verify the agreed interface"`.
The first call exits with code 3 and a pending message. The worker retries the
same command after approval while its run remains active. This does not suspend
the scheduler timeout or restart a finished worker. Ordinary task-local reads
need no approval. Comment turns cannot request this additional access.

The source task of the requesting worker receives three kinds of events.

| Event | Meaning |
| --- | --- |
| `POLICY_REQUEST` | Read one exact ref path and SHA-256 version, bound to the active run and item |
| `POLICY_DECISION` | Allow once, allow for this run, or deny the requested version |
| `POLICY_USED` | The gateway authorized the read before handing the result to the client |

Pending requests appear in Inbox and the thread. Item detail retains the decision.
The dashboard posts the request ID and choice to `/api/policy/decide`. Under the
task board lock, only the first decision for an open request wins. The gateway
checks the version of the bytes it returns under a run-scoped grant. A failed
delivery after consumption still uses up a one-time grant. Repeated pending
requests share a card. Each run can create at most 20 requests. Run completion
or task closure expires outstanding requests and grants.

This pilot trusts the existing dashboard operator interface. It does not authenticate
each operator or prevent a process with dashboard access from acting as an operator.
Keep that HTTP interface inaccessible to untrusted workers. Only the scoped socket
should be reachable. This feature does not reconfigure a running network sandbox.

`AGENT_FINISHED` carries only what the run's end adds (`outcome`, `cost_usd`, `data`): it does not
repeat its AGENT_STARTED's `role`, nor `author` / `session_id` unless they changed during the run.

The optional `AGENT_FINISHED.data.context` summarizes CLI requests for that run.
`refs_listed` counts successful `blast bb refs` listings, including empty ones.
`refs_read` groups successful `bb refs FILE` and `bb ref refs/<task>/<file>` reads by
resolved ref path. Each row stores `path`, `reads` and `chars` (the last file length in
characters). A temporary per-run journal outside `refs/` is removed after the finish
commits. A damaged or truncated journal sets `incomplete` to true. A missing context
means no measurement is available. To inspect one finish, run `blast bb ref 't12#8'`
with the actual event id.

Collection is best effort. Direct filesystem reads, prompt injection of file contents
and manual commands without a run id are outside its scope. Counts describe CLI
output and cannot establish that the agent used the material.

Each fact is written once. Every board reader goes through `blast.core.iter_board_records`,
which puts the left-out fields back (a message's `summary`, a finish's `role` / `author` /
`session_id` from its start), so the engine, the dashboard API and `bb` see every record whole.
Writers write through `compact_record`.

### Task state and settings

**[DONE]**

A task is in exactly one state, `run`, kept in its `settings.json` beside the board
(`projects/<id>/tasks/t<n>/settings.json`, `core/settings.py`):

| `run` | meaning | entered by |
|---|---|---|
| `draft` | declared; nothing starts yet (`idle` in legacy files reads as `draft`) | `bb declare` (default); a person's `set --run draft` |
| `running` | the scheduler starts ready items, comment turns, and pending director turns | `bb declare --running` (alias `--auto`); `bb add --new ... --running`; messaging a draft (`bb msg`); `set --run running` |
| `paused` | nothing new starts; runs in flight finish | a person's `set --run paused` |
| `closed` | the task has ended; nothing new starts; runs in flight finish | `RESOLVE_TASK`, and nothing else |

`run` is the only lifecycle axis: there is no `auto` setting (removed in `t66`; `clean_settings` ignores a
legacy `auto` key on disk). A `running` task with no `flow` and a `director` other than `"none"` is
**directed** (`is_directed_task`): its director is on duty, so `on_idle` wakes it when the task starts, drains
or is stuck, and `on_route_stop` wakes it when one branch stops (a blocked step, a failed review, a dead end,
or a reactive `next: null`) while other items still run. `director: "none"` (written by `bb add --new`, or
`blast set --director none`) means a person directs the task: it runs ready items and `next` chains, then
waits. A person's message puts the planner back on duty. A task is never closed behind a person's back.

While `run` is `closed`, the file also holds `outcome` (`RESOLVED`, `ABANDONED` or
`BUDGET_LIMITED`): how the task ended. A closed task's file reads, for example,
`{"run": "closed", "outcome": "BUDGET_LIMITED", "max_cost_usd": 70.0, "director": "planner"}`.
The same file holds the knobs: `max_cost_usd`, `max_attempts`, `director`, `models`.

- **The file is the truth; the board keeps the history.** Every write to `settings.json` is
  copied onto the board record that caused it: `TASK_CREATED` for the settings a task starts with,
  `TASK_UPDATED.changes` for a person's change (with its `reason`), `RESOLVE_TASK` for a closing.
  The thread renders these copies. Nothing reads them back: the scheduler, gates, CLI and
  dashboard read the file. The file and the record are written under the same `LOCK_EX`, record
  first. A crash between the two leaves the file unchanged, so the task is as before, and the
  thread holds one line too many.
- **The outcome goes with `closed`.** The file holds `outcome` exactly while `run` is `closed`:
  closing writes both, and leaving `closed` removes it in the same write. Its copy is on the
  `RESOLVE_TASK`, with the summary; readers take only the conclusion's text from the last
  `RESOLVE_TASK`. A `blocks` link is cleared only by a blocker whose file says `closed` with
  outcome `RESOLVED`.
- **One way in, one way out.** Only `RESOLVE_TASK` enters `closed`, so a closing always has an
  outcome and a summary. `set --run closed` is refused, and so is a `RESOLVE_TASK` on a closed
  task. Only a person leaves `closed`, with `set --run running|paused|draft` or the dashboard's
  Resume: the same change that resumes a paused task.
- **Readers ask the file only.** "Open" means `run != "closed"`; the scheduler starts work only when
  `run == "running"`, and `on_idle` / `on_route_stop` wake the director by themselves only when the task is directed (`director != "none"`, no `flow`). `/api/state` gives each task `run` and `outcome` (`null` unless closed).
  `bb ls`, `bb show` and the dashboard label a closed task the same way: `closed · <OUTCOME>`.
- **Removed:** the task field `status`, the value `EXPLORING`, `changes.status` on `TASK_UPDATED`,
  the reopening branch of the fold, the `auto` setting (the dashboard's `▶ Auto` / `⏸ Pause auto`, `blast set --auto`, the one-shot `start_wake`), and the turn budget
  (`budget_max_turns`), whose turn-based tasks are gone.

### Rules

**[DONE]**

- Events may reference messages; messages never
  reference events.
- A task's declaration (`title`, `goal`, `constraints`, `tags`) is derived by replaying
  `TASK_CREATED` and `TASK_UPDATED`. How it runs (`run` and the knobs) is read from
  `settings.json`, never from the board (Task state and settings above).
- Consumers choose the record kind their projection needs. Prompt assembly reads ordered entries, including run events for observation cursors.
- `bb show` prints messages only; `bb show --all` interleaves events (`TASK_CREATED`, `TASK_UPDATED`, `AGENT_STARTED`, `AGENT_FINISHED`).
- Dashboard: message cards from msgs; runs/steps panels from events.
- Ref files are named after message ids (`refs/t1/t1.3-handoff.md`, stored at `tasks/t1/refs/t1.3-handoff.md`).

## Implementation decisions

**[DONE]**

Message and event counters advance independently within a task. The creation event is `tN#1` and the first message is `tN.1`. Run pairing uses `AGENT_FINISHED.started`. Item state and attempts are projected from the folded item patches. See [item-state.md](item-state.md#item_updated).

## Out of scope

Migration code in `blast/` (a cutover archives the old home and converts carried tasks with a
one-off script, [projects.md](projects.md) §4.11), renaming the file.
