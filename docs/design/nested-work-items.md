# Nested work items: tasks and steps as one concept

Status: design; partly built. The standalone item landed as the `manual` task kind plus
`blast bb add --new TITLE --role R [--auto]` (one item, no director); nesting, `--parent`, `blast bb ready`
and the collapsed board are not built. A follow-up to [work-items.md](work-items.md), built after it. It
changes what people see and how small work is declared; it adds no new machinery to the harness.

## Goal

Collapse `Task` and `Item` into a single concept: **everything on the board is an Item, with optional nesting (parent and sub-items).**

A small piece of work does not need a container task plus a planner round just to run one step. A big piece of work does not flood the main board with dozens of internal steps.

## Model

Every unit of work is an `Item`:

- **Standalone item (`t13`)**: a top-level item with a worker role (`implementer`, `explorer`, `reviewer`, `human`). It has no sub-items and no planner. `t13` itself is `ready`, runs in one agent run, ends with a `REPORT`, and is `done`.
- **Parent item (`t14`)**: a top-level item that is broken into **sub-items** (`t14/lru`, `t14/compact`, `t14/impl`), either by a director (`role: planned`) or directly by a person / interactive `claude` or `codex` session.

```bash
# Small backlog item: top-level leaf item, runs directly
blast bb add "Add --json flag to ls" --role implementer

# Big task: top-level parent item with sub-items
blast bb add "Redesign cache eviction" --role planned
blast bb add "Measure LRU memory" --parent t14 --key lru --role explorer
blast bb add "Measure compaction pause time" --parent t14 --key compact --role explorer
blast bb add "Implement winning policy" --parent t14 --key impl --role implementer --after lru,compact
```

To the harness, gates, and scheduler, **`t13` and `t14/lru` are identical**: both are leaf items with a role, `after` dependencies, retry limits, and a `REPORT`.

## Identity and dependencies

| Kind | Key | Parent | Allowed `after` targets |
|---|---|---|---|
| Top-level item | `t13` | `None` | Other top-level items (`t12`) or sub-items (`t14/lru`); needs cross-task `after` |
| Sub-item | `t14/lru` | `t14` | Sibling sub-items (`lru` $\to$ `t14/lru`); items of other parents need cross-task `after` |

- A top-level item without sub-items is a **leaf item** and is scheduled directly when `ready`.
- Once a top-level item has sub-items (or `role: planned`), the parent itself is not run by a worker; its state is derived from its sub-items (`running k/n`, `waiting`, `blocked`, `done`).
- When all sub-items of a parent item are `done` or `dropped` (and no director adds more), the parent item is `done`.

## What the board shows

If every sub-item (`t14/lru`, `t14/compact`, `t14/impl`) sat at the top level alongside `t13` and `t15`, the board would turn into noise. Instead, three views project the same items:

### 1. Main board (`blast bb ls` and Dashboard overview)

- **Top-level items (`t13`, `t14`, `t15`)** each take one row.
- **Sub-items (`t14/*`)** are **collapsed into their parent's row** as rolled-up progress (`[running 1/3]`)—**except** when a sub-item is waiting on a person or blocked, in which case it bubbles up to `NEEDS YOU` at the top of the board:

```text
NEEDS YOU
  t14/impl     [waiting: approve]  implementer  Implement winning policy (after t14/lru)
  t11/migrate  [blocked]           implementer  Run schema migration (retries exhausted)

OPEN
  t13          [ready]             implementer  Add --json flag to ls
  t14          [running 1/3]       planned      Redesign cache eviction (running: t14/compact)
  t15          [waiting]           implementer  Update CLI docs (after t13)
```

- Small backlog items (`t13`, `t15`) are visible directly on the board.
- Internal steps of a big task (`t14/lru`, `t14/compact`) stay tucked inside `t14` while they run or finish, and only surface on the main board when they need human attention.

### 2. Parent drill-down (`blast bb show t14`)

Shows `t14`'s sub-items, their `after` dependencies, and their `REPORT` headlines:

```text
t14  Redesign cache eviction [running 1/3 · $0.42 / $5.00]
  ✓ t14/lru      [done]              explorer     Measure LRU memory — RSS 11.8 MB at 10k entries
  ● t14/compact  [running]           explorer     Measure compaction pause time
  ○ t14/impl     [waiting: compact]  implementer  Implement winning policy (after lru, compact)
```

### 3. Ready queue (`blast bb ready`)

Returns all **ready leaf items** across the board, whether top-level items or sub-items:

```text
t13          implementer  Add --json flag to ls
t14/compact  explorer     Measure compaction pause time
```

Both the background scanner and an interactive `claude` / `codex` session pull from this same `ready` set.

## How this maps onto work items

Nothing here needs a second kind of record. A top-level item is a task; a sub-item is an item of
that task.

| Here | In work-items.md |
|---|---|
| top-level item `t14` with sub-items | a task of kind `planned` (or one whose items a person adds) |
| standalone item `t13` | a task of a new kind `single`: its handler adds one item with the task's role on `start`, closes RESOLVED on `drained` and ABANDONED on `stuck`. No director runs. |
| sub-item `t14/lru` | item `lru` of task `t14`. `t14/lru` is how the CLI and dashboard write it; the key on the board stays `lru`. |
| parent state (`running 1/3`, `done`) | derived from the task's item states and its status |
| `NEEDS YOU` | items that are blocked or waiting on a person, across tasks |
| `[waiting: approve]` | an unapproved `approve` item whose dependencies are done |

Keys are flat within a task, as in work-items.md. Task ids cannot contain `/`, so the first
segment of `t14/review/par.1/b` is always the task.

What this needs beyond work-items.md, each already listed there under *Swarm*:

| Feature | Needs |
|---|---|
| `after` on an item of another task (`t15` after `t13`) | cross-task `after` |
| `blast bb add --parent` from a running agent | mid-run `add` |
| an interactive session taking an item from `blast bb ready` | the `CLAIM` record, so the scanner does not start the same item |
| a background writer beside the user's checkout | worktree isolation |

Until those exist, `blast bb add --parent` and `blast bb ready` are for people, and `after` stays
within one task.
