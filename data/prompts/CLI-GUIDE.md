# Blast CLI guide

A quick reference for working the Blast board from a CLI. For the exact flags and
forms of any subcommand, run its `--help` — that is always the source of truth for
the installed version. This guide names the commands you reach for most; it does not
list every flag.

## Common commands

Read and hand off (the bulk of the work):

- `blast bb ref <ID|refs/...>` — read a record, memory, or an attached `refs/` file (diffs, logs, docs). An image or binary prints its meta and disk path.
- `blast bb ref --attach <FILE> [--description TEXT] [--task T]` — copy a local file (at most 10 MiB) into the task's `refs/`. Not available in a sandboxed run.
- `blast bb show <TASK> [--item <KEY>]` — the task's state, or one item's assignment and the reports it waits on.
- `blast bb refs [TASK]` — list a task's attached files.
- `blast bb context [TASK]` — prior cards and document summaries for the next turn.
- `blast mem query "<QUERY>"` — search long-term memory. Memories are in English: query in English.

Do and finish an item:

- `blast bb report [--item <KEY>] (--form - | --summary "..." | --blocked "...")` — end an item: submit its filled form, a short summary, or BLOCKED.
- `blast bb ask "<TITLE>" --questions '[...]'` — yield a question card for a person.
- `blast bb yield <TASK> --items <JSON>` — hand child items to the harness and wait for their forms, then resume.
- `blast bb test run` — run the project's tests once per content and keep a structured ref.

Direct and configure (operator / planner):

- `blast bb add` / `blast bb declare` — file a work item / declare a task.
- `blast bb msg <TASK> "..."` — start a director turn (relay direction to the planner).
- `blast set [--project|<TASK>] ...` — project and task settings (effort, model, max-cost, director, tags).
- `blast set --show-sandbox` — read-only role x model sandbox matrix of the project's fleet.

Deliver:

- `blast bb merge <TASK>` / `blast bb merged <TASK>` — merge a worktree branch / record a hand merge.
- `blast bb commit <TASK>` — checkpoint the checkout in git.

Less often: `blast bb ls`, `blast bb watch`, `blast bb reply`, `blast bb resolve`, `blast bb retry`, `blast bb drop`, `blast bb diff`, `blast bb checkpoint`, `blast project show|init`.

For the exact arguments of any subcommand, run `blast bb <sub> --help`.
