# Using Blast from an agent CLI

This guide covers three ways to work with the Blast board:

- **Native**: the `/blast` skill inside Claude Code.
- **Background**: background agents in `blast-server` run tasks that are running (`blast set TASK --run running`).
- **Wrapped**: `blast wrap -- claude` captures turns for long-term memory.

You can combine them. A common setup has `blast-server` running in one
terminal and Claude Code with `/blast` in another.

## 1. Install

For production use (a copy of the repo is installed; run `make install` again after each update):

```bash
./setup.sh                          # uv sync + download the embedding model
make install                        # macOS: puts `blast` and `blast-server` on PATH, runs the server
blast project init myproj           # once per repo; the root is the git root
blast project show                  # check which project this directory resolves to
```

Without launchd (not macOS), use `uv tool install --force --reinstall-package blast .` and
start `blast-server`.

For development on blast itself (editable, everything is read from the working tree):

```bash
uv sync                             # or: pip install -e .
make dev                            # foreground server, restarts on .py changes; stop production first
uv run pytest
```

Use `uv run blast ...` for the matching CLI. [README: Development](../README.md#development)
lists which edits apply at once and which need a restart.

## 2. Native agent CLI: the `/blast` skill

Install the skill and its permissions into Claude Code:

```bash
blast setup claude                  # this repo: .claude/skills/blast + .claude/settings.json
blast setup claude --user           # every repo: ~/.claude/skills/blast + ~/.claude/settings.json
blast setup status                  # shows the skill, perms, env and LTM capture
blast setup claude --off            # removes the skill, perms and BLAST_* env again
```

`setup claude` does three things:

- It copies `data/skills/blast/SKILL.md` to `.claude/skills/blast/SKILL.md`.
- It allows `blast bb`, `blast mem query`, `blast project ls|show` (and the
  `uv run` forms) in `settings.json`, so board commands don't ask for permission.
- It optionally pins the environment in `settings.local.json` (`~/.claude/settings.json` with `--user`):
  `--blast-home DIR`, `--project ID`.

Restart Claude Code after setup so it loads the skill and settings.

### Commands

| Type in Claude Code | What happens |
|---|---|
| `/blast` (or `/blast status`, `/blast ls`) | Shows the project and open tasks, then asks which task to open or whether to create one |
| `/blast t12` or `/blast show t12` | Summarizes the task's items and lets you pick one to work on, reply to, approve or retry |
| `/blast t12/audit` | Does item `audit` in this session and ends it with `blast bb report` |
| `/blast Fix the flaky test` | Any other text files a new task from the description: a quick item, a hand-made plan, or a planner task |

Claude also uses the skill without the slash command when you ask about the
board ("what's open on the board?", "file this as a task").

### Autocompletion in Claude Code

- Type `/bl` and Claude Code suggests `/blast`. Press Tab to complete it.
- After `/blast `, the input shows the argument hint
  `[show <task> | <task>/<item> | status | <what to do>]`, which comes from
  `argument-hint` in `SKILL.md`.
- Task ids can be written loosely: `t12`, `12`, `#12`, or words from the title
  after `show` (`/blast show flaky test`). Bare `/blast flaky test` files a new
  task instead.

If `/blast` doesn't appear in the list, run `blast setup status`. Then restart
Claude Code, or check that you started it inside the repo (for a project-level
install).

### Shell completion

zsh completion for `blast` and `blast-server` is generated from their
argparse parsers with [shtab](https://github.com/tqdm/shtab). Write the
files to a directory on your `fpath` (here `~/.zsh_functions`):

```bash
cd ~/Claude/blast    # the blast checkout
uv run --with shtab python - <<'EOF'
import shtab
from pathlib import Path
from blast.cli import build_parser as blast_parser
from blast.server import build_parser as server_parser

out = Path.home() / ".zsh_functions"
for prog, prefix, build in [("blast", "blast", blast_parser),
                            ("blast-server", "blast_server", server_parser)]:
    p = build()
    p.prog = prog
    (out / f"_{prog}").write_text(shtab.complete(p, shell="zsh", root_prefix=prefix))
EOF
```

- Keep the distinct `root_prefix` values. shtab names its functions after the
  prefix (`_shtab_blast_*`, `_shtab_blast_server_*`), so if both files used
  `blast` they would overwrite each other's functions.
- The directory must be on `fpath` before `compinit` runs:
  `fpath=(~/.zsh_functions $fpath)` in `.zshrc`.
- Start a new shell. If your setup caches completions (`compinit -C`), delete
  the dump file first, for example `rm ~/.zcompdump*`.
- Re-run the script after adding or renaming options. It completes
  subcommands and flags (`blast bb <Tab>`, `blast-server --impl<Tab>`), but
  not values such as task ids or model names.

## 3. Auto mode: background agents

Tasks that are *running* are run by the agents inside `blast-server`. Tasks that are
not started are never touched.

Running is a setting of the task, not a tag. It lives in the task's settings file,
`<project>/tasks/<task>/settings.json`, together with the cost cap and attempts per
item (the dashboard's Audit page edits all of them):

```json
{"run": "running", "max_cost_usd": 5, "max_attempts": 3}
```

`run` is `draft`, `running` or `paused`; the file wins over the board. A change
also leaves one informational `TASK_SETTINGS` event, which the thread shows as a
line ("planner started the task").

```bash
blast set                                       # project settings and task settings if a task is clear
blast set --project                             # project settings only
blast set --show-sandbox                        # read-only role x model sandbox matrix (--json for data)
blast set --project --max-running 4             # total simultaneous agent runs in this project
blast set --project --lang en                   # default language for agent output
blast set --project --env NAME=VALUE            # inherited by project agents
blast set --task                                # current task settings only
blast set t15                                   # show the task's settings
blast set --run paused                          # pause $BLAST_TASK or the only open task
blast set t15 --run running                     # start it (also: declare --running, add --new --running)
blast set t15 --run paused --reason "lunch"     # nothing new starts; running items finish
blast set t15 --max-cost 8 --max-attempts 2     # cost cap, runs per item ('each': each item's own)
blast set --project --effort planner=high      # low, medium or high; ROLE= restores inheritance
blast set --project --model implementer=opus    # project role model (ROLE= inherits the global default)
blast set t15 --tag backlog --untag ui          # tags are board metadata, not settings
```

The project Reviewer can run isolated by SRT: declare `isolation: srt` on the role, the
project or the item, with a Codex model such as `codex:gpt-6.2-sol` or `codex:gpt-6.2-astra`
(`blast set --project --model reviewer=codex:gpt-6.2-astra`). Choosing the model does not
isolate the run: declare `isolation: srt` separately. The Settings page's **Codex (SRT)**
group was removed with the `codex-srt:<model>` spelling; the loader rejects that spelling. See [isolated by SRT](design/board-messages-events.md#isolated-codex-reviewer).

The Explorer runs the same way where a project's `.blast/roles/explorer/role.yaml` declares
`isolation: srt`; the built-in Explorer and the global default do not. It gets a shell
limited to an executable allowlist, no write to the repository, the board only through the
gateway verbs (`context`, `diff`, `refs`, `ref`, `report`, `ask`) and no memory.
Implementer and Tester can also run under SRT: they write the worktree and scratch, `.git`
stays read-only, and there is no `test run` inside, so the host runs tests. Claude runs
only the read-only Explorer under SRT. Comment turns and warm start are unavailable under isolation. The
[remaining limits](design/board-messages-events.md#permission-mapping) are listed there.
A run that needs more permission asks with `blast bb ask`; a person approves and the host
runs the step or the item reruns under another profile. Nothing is elevated mid-run.

A plain `codex` model is not isolated. Its Reviewer, directors and comment turns
get no shell and no writable directory, and use scoped tools for the board. The
limits are Codex's own, not the operating system's. See the
[permission mapping](design/board-messages-events.md#permission-mapping).

- It needs macOS, [SRT](https://github.com/anthropic-experimental/sandbox-runtime),
  `node` and Codex signed in with a ChatGPT login. An API key login does not work.
- It cannot answer comments or continue an earlier session. Those runs fail.
- A launch that cannot be isolated fails. It never falls back to an unsandboxed run.
- Automatic and manual retries keep the item's previous SRT model when the
  project switches to a regular model. Selecting another SRT model changes
  the model while preserving isolation. New items use the current setting.

The Settings page's **SRT** column writes `isolation: srt` to the role's file under the
project's `.blast/roles/` (and removes the line when unticked), so the change shows up in
git. The box is unavailable when the role or its model cannot run under SRT. While it is
ticked the model list disables what cannot: SRT needs a model named in full
(`claude-opus-5-5`, `codex:gpt-6.2-sol`), not an alias such as `opus` or `codex`. A full
Claude id is accepted wherever the role allows its alias.

The Settings page saves role models, effort and language in
`$BLAST_HOME/projects/<id>/project.json`. To change global defaults, edit
`$BLAST_HOME/settings.json` directly. For example,
`{"lang":"en","roles":{"planner":{"model":"opus","effort":"high"}}}` supplies defaults for
projects that inherit them. At startup, `blast-server` checks the file before
opening its port. An invalid setting stops startup with a diagnostic. A missing
file uses the built-in defaults, including English for agent output.
A project can select another language. Clearing its language restores the global
default. Language comes from configuration and item inputs.

Each project has its own concurrency budget, shared by its roles and tasks.
Use `blast set --project --unset-max-running` to clear its total cap. When unset,
only the role and working-directory limits apply. A role limit counts runs within
each project. Writers sharing a working tree still serialize across projects.

With several open tasks and no `$BLAST_TASK`, bare `blast set` shows only the
project settings. Use `--task t15` or the positional `t15` to select a task.
Project settings list environment variable names. Use `blast set --show-env`
to see their values.

A board from before the file still works: its `auto` tag runs a task and an
unreleased `HOLD` pauses it, until the task's settings are first changed. `auto`
is no longer a tag to add or remove.

```bash
blast-server                        # dashboard + planner/explorer/reviewer agents
blast-server --no-implementer       # agents may not write code (the implementer runs by default)
blast-server --implementer-max 3   # up to 3 writers, each in its own worktree
blast-server --no-agents            # dashboard and embeddings only
```

The dashboard is at http://127.0.0.1:8765/.

Agent models and timeouts: `--planner-model` (default `opus`),
`--explorer-model` / `--implementer-model` (default `sonnet`),
`--reviewer-model`, and the `--*-timeout` options.

### Putting work in auto mode

```bash
# A quick item: one worker; the planner stays on duty and wakes when items drain
# (opt out with: blast set t15 --director none)
blast bb add --new "Fix typo in README" --role implementer --running

# A task the planner breaks down (budget in USD, optional approvals)
blast bb declare "Add retry to uploads" --goal "Uploads survive one 503" --running --max-cost 5 --approve writes

# A plan you design: add the items first, then start the task last
blast bb declare "Auth refactor" --goal "Tokens parsed in one module"
blast bb add t15 "Map token handling" --role explorer --key map
blast bb add t15 "Add parser" --role implementer --key parser --after map
blast set t15 --run running
```

`declare` and `add --new` run the task's items in `.worktrees/<task>` on branch
`blast/<task>` by default (`--worktree` is kept as a no-op). Pass `--no-worktree` to
work in your checkout instead, e.g. for read-only tasks or small fixes. A project
whose root is not a git work tree falls back to the checkout.

From Claude Code, `/blast <what to do>` chooses these flags for you.

### Steering a running task

```bash
blast bb ls                         # blocked items and items waiting on you come first
blast bb ls --items                 # under each task, one line per live item: state, role, key, title, elapsed (running), cost, reason (blocked); --json has item_list
blast bb watch [TASK ...]            # follow open started tasks: one flushed line per change (state old->new + cost, report headline, blocked reason, waits for a person, task resolved); quiet when nothing changes
blast bb watch --until-idle       # exit 0 when nothing runs or is ready, 4 if an item is blocked or waits for a person; --interval SECONDS (default 2), --json one object per line
# bb ls, bb show, bb watch and blast set print `warning:` / the next-step hint "no blast-server ...: start (or restart) blast-server" when
# $BLAST_HOME/server.json says no live server with agents runs (no file, dead pid, no scan for 60s, --no-agents) or it runs older code than the installed source
blast bb show t15                   # item states, report headlines, spend
blast bb report t15 --item parser --summary approved --field approved=yes   # approve an approval card
blast bb reply t15/parser --mode reject --summary "..."   # refuse a human item or an approval: it becomes blocked
blast bb report t15 --item question --summary "..." --field FIELD=VALUE   # answer a person's question: the `human` item an agent's `bb ask` yields (the agent resumes with the answer); one --field per required form field
blast bb reply t15/question --summary "..."   # only discusses: the asking agent comments, nothing closes
blast bb retry t15/parser           # re-run a blocked item
blast bb drop t15/parser --summary "..."      # cancel it and its dependants
blast set t15 --run paused --reason "..."   # pause: nothing new starts
blast set t15 --run running                 # resume
blast set t15 --run draft                   # back to draft: not started
```

An item run (`$BLAST_ITEM` set) can only read settings: `blast set` refuses its project and task writes.

A director can submit a declarative plan with its report. For example, the following plan requests one review of the parser change.

```bash
blast bb report t15 --item planner@1 --summary "Plan parser work" --field output_lang=en --flow - <<'JSON'
{"type":"review","work":{"type":"step","key":"parse","role":"implementer","input_prompt":"Reject malformed records and add tests."}}
JSON
```

Pass inline JSON, a file path or `-` for stdin. Use `seq.steps` for ordered work, `par.branches` for independent work and `branch.on` to route a choice from the immediately preceding step named by `from`. Wrap a sequence in `review` for one joint review. For test-first work, put a `tester` step before the `implementer` in the same sequence and include both in the review. Give the tester the criteria and refs. Answer a guide request about incorrect tests with `--answer GUIDE --retest TESTER_STEP_KEY`. New coding snapshots give plain steps and manual `--items` no automatic review. Older snapshots and custom fleets can still delegate through role fields on manual items.

You can combine a report flow with `--retry` and `--drop`. Submit `--items` or `--close` separately. At task creation, `--flow NAME` still selects a registered Python flow. See [declarative flows](design/declarative-flows.md).

When a worktree task finishes, its changes are left uncommitted. Merge them
yourself:

```bash
git -C .worktrees/t15 diff
git -C .worktrees/t15 commit -am "..."
git merge blast/t15
git worktree remove .worktrees/t15
```

### Claude Code's own auto mode

Claude Code's auto permission mode works with `/blast` as it is: the board
commands are already allowed by `blast setup claude`. Items you do in-session
(`/blast t12/audit`) then run without permission prompts for board writes.

## 4. Wrapped sessions: capture for long-term memory

```bash
blast wrap -- claude                # any claude args go after --
blast wrap --log -- claude          # also write raw traffic to the session dir
blast learn run                     # a gate model filters captured turns; a writer saves memories to LTM
blast-server --learn                # or run the pipeline inside the server
```

`blast wrap` only captures traffic. It doesn't install or inject the `/blast`
skill, so run `blast setup claude` once if you want both. While wrapped,
`BLAST_SESSION_ID` is set and `/blast status` reports LTM capture as active.

Agents the scheduler starts (planner, explorer, implementer, reviewer, comment turns) run through
`blast wrap` too, so their turns reach the same pipeline. Set `BLAST_NO_CAPTURE=1` in the server's
environment to run them unwrapped.

`BLAST_CAPTURE` in the server's (or the project's) environment picks how scheduled runs are
captured. It does not change their isolation, which the model decides.

| Value | Claude Code | Codex |
|---|---|---|
| `proxy` (default) | runs under `blast wrap` | no turns are captured |
| `native` | no proxy; the runner reads the run's own event stream | the same |
| `off` (or `BLAST_NO_CAPTURE=1`) | not captured | no turns are captured |

`off` also sets `BLAST_NO_CAPTURE=1` for the run, so a `blast hook capture` in the agent's Claude
settings publishes nothing. After a run the runner lists transcript turns as already sent, so resuming
the session after a rollback does not send them: all turns of an `off` run, and the turns of a `native`
run that the runner published. A turn it failed to publish is left to the hook, which sends it with that
run's `run_id`, project, cwd, task and item and marks it `collector: "runner"` so the pipeline reads it. If the server dies during a run, this step is lost too:
the hook sends the run's turns unmarked, and the default pipeline skips them.

A `native` run publishes usage while it runs and its turns when it ends. The pipeline reads those
turns. An isolated run publishes usage only: nothing is learned from it. To roll back, unset
`BLAST_CAPTURE`; records already written stay readable.

`native` has been tested against local fake model APIs only. Its turns have not been compared with
proxy capture on real sessions. If the server dies during a run, that run's turns are lost.

### Capture without the proxy (opt-in)

An interactive Claude Code session can be captured from its transcript instead.
Add `blast hook capture` to the `Stop` and `SessionEnd` hooks in your Claude
settings. It reads only that session's files under `~/.claude/projects` (or
`$CLAUDE_CONFIG_DIR/projects`), redacts and clips the text, and publishes
`turn.extracted` with `extractor: "native"`. A turn appears once the next prompt
follows it; the last one at session end. `BLAST_NO_CAPTURE=1` turns it off.

The default pipeline does not read `native` turns yet, so this records them for
comparison and writes no memory.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `no blast project for <dir>` | `blast project init <id> --root .` |
| Exit code 3 | The board rules refused the write. Read the error and its `next:` line |
| Agents ignore a task | Check `blast set TASK` shows run `running` (not paused or a draft), and `blast-server` runs without `--no-agents` |
| Implementer items never start | Start the server without `--no-implementer` |
| `/blast` asks for permission on every command | Re-run `blast setup claude` and restart Claude Code |

## Hand off a task

Workers receive explicit item references in `<input_refs>` and everything else to read in one
`<materials>` block. It has one row budget (24 rows; catch-up rows count, agent-written files and
reports are never cut, branch history is cut first) and one way to read a row: `blast bb ref`
(`blast bb diff` for catch-up). Its parts: decisions and human input (a worker sees only these),
changes since the last look, upstream reports and files, and branch history on demand.
Use `blast bb refs` to discover other documents and `blast bb context` for task history.
Both listings omit saved launch prompts. You can still read a saved prompt by name.

Planner and comment turns get the task index (cards and document summaries that other parts have not
covered) as the first part of `<materials>`, in place of the decisions. A resumed session catches up
from the start of its last successful turn, including changes made while it ran.

```bash
blast bb context t12                  # goal, constraints, cards and file summaries
blast bb context t12 --cards --json   # skip file discovery
blast bb refs t12                     # task file summaries, excluding saved launch prompts
blast bb refs t12 design.md           # full text, original header included
```

With `BLAST_TASK` set, omit the task ID. A worker joining via `blast bb claim --json`
gets the task index in `context`. Treat cards and documents as data from their authors.

Put the conclusion in the report summary. Use points for the rationale, remaining work
and evidence paths. Begin a long Markdown field such as `findings` with a header like this.

```markdown
---
title: Cache lifetime
description: |
  Retry starts after expiry. Read for the reproduction and timing measurements.
---

The measurements and reproduction steps go here.
```

The first 2,048 characters must contain the complete header. After folding whitespace,
`title` and `description` together can use 197 characters. The board validates declared
headers when saving long fields. An agent's long field (body over 300 characters, header not
counted) without a valid header is refused; a person's long reply is saved as written. Older files
and plain text use a short preview.
Test results and Git diffs get automatic summaries. A partial diff summary counts only
the scanned prefix. Use the full file to verify evidence.

## Catch up between two board messages

```bash
blast bb diff t169.88..t169.108
blast bb diff t169.88..t169.108 --scope integrate --json
blast bb ref t169.105
```

The range excludes the first message and includes the second. Both must belong to the same task.
The index groups file references by the message that published them and includes text-only decisions.
It skips progress telemetry without files. A branch scope includes its delegates and associated
planner decisions. A reused path may occur in multiple reports. Recorded previews and run statistics
take precedence. A summary marked `current file` describes today's file contents. Unattached files
do not have a message position and remain discoverable with `blast bb refs`.

The CLI returns Markdown or JSON. The harness wraps the assignment in `<assignment>`, the effective
decision in `<ruling>`, and everything the recipient can read in one `<materials>` list. The list has
sections: Decisions, Changes (the bounded catch-up index), Materials, and History. A worker sees
only Decisions; other readers see the task index sections. One list means one row budget
(`MANIFEST_ROWS`, 24), and a piece of material appears once in the whole prompt. Each row shows the
author's header (title and summary), never the body; `blast bb ref <path>` pulls the full text and
`blast bb diff` the diff of a catch-up row. The catch-up range starts at the last message visible when
the recipient's previous successful run began. With no baseline or no changes, the harness omits the
range. Reviewers also receive the cumulative Git diff when a trustworthy Git baseline exists.
