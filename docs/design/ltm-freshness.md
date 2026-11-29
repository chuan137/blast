# Long-term memory freshness

## Problem

A memory stays `ACTIVE` until a later write supersedes it (`_load_memories` in
`blast/core/memory.py`). Nothing ties it to the code it describes, so it goes stale silently when
that code changes. Replaying a backlog (`blast learn run --from-start`) makes this worse, because the
writer records how the code *was*.

Observed on the `extract` backlog: `e_a0fb775bb557` says `_flag()` returns `idle/running/paused`,
but `3013a08` renamed `idle` to `draft` and `58f5cd9` added `blocked`. `e_5cd8bb8760b9` says bare
`python` is not on PATH, which is machine-specific and false here. Both are snapshots of code or
environment, not knowledge.

## Core model

Long-term memory stays easy to maintain when it holds few, durable facts and stale ones are easy to
find and retire. There is no new state, record type or engine.

| Piece | What |
|---|---|
| **Write less** | The writer keeps only what code and git cannot tell: constraints, decisions with their *why*, postmortems, user preferences. It never stores what the code currently does. |
| **`payload.source`** | `{repo, commit, task?, item?}`: the git repo the turn actually worked in, the commit at the turn's end (or write time for manual learnings), and the blast task or item that produced the turn (if any). This is provenance only. |
| **`blast mem stale`** | Lists `ACTIVE` memories whose named files changed in `source.repo` since `source.commit` (git diff, computed on demand). |
| **`blast mem retire` / `mem replace`** | CLI over the existing `supersede_memory`: `DEPRECATED`, or superseded by a new text. |

```
write (durable facts only, + source) ──► ACTIVE ──► mem stale (lists it) ──► mem retire | mem replace | leave it
```

## Mechanics

- **Writer rule** (`blast/prompts/pipeline/writer.md`). Drop a candidate that describes current code
  behaviour (signatures, return values, field names, labels, file layout): "the code is the source
  of truth". Also drop machine-specific facts (PATH, installed tools, local ports) unless the user
  stated them as a rule. Keep the reason behind a choice, never the choice's current spelling.
- **Source on write.** `MemorySink.write` and `bb resolve` learnings fill `payload.source`:
  - `repo`: the absolute path from `git -C <cwd> rev-parse --show-toplevel`. In a multi-repo project
    the turn's `cwd` may be in a sub-repo or sibling repo, not the project root.
  - `commit`: for captured turns, `git rev-list -1 --before=@<ended> HEAD`; for manual learnings,
    current HEAD. This keeps backlog replay anchored to the code at the time of the turn.
  - `task` and `item`: `$BLAST_TASK` / `$BLAST_ITEM` of the captured agent. `blast wrap` copies them
    onto `session.started` and each `turn.extracted`. Interactive sessions have none.
  - The record's existing `repo` name is set to the basename of `source.repo`, instead of always
    `repos[0]`, so LTM scoping follows the repo that was worked in. A repo name must be included in
    the project's `repos` for default project-scoped queries; otherwise use `--scope all` or add it
    with `blast project add-repo`.
  - Any field that cannot be found is omitted.
- **Why the task is not the anchor.** A task says *why* and *where* a memory came from, and
  `mem stale` shows it so a person can open the task (`bb show`) before deciding. It cannot say
  whether the code has moved since, because the code keeps changing after the task closes, and
  interactive turns have no task. Staleness therefore uses `repo` + `commit`.
- **`blast mem stale [--json]`**:
  - Each `ACTIVE` memory gets a base: `source.repo` + `source.commit`. For older memories without a
    source, it uses the project root whose git-root basename matches the memory's `repo` and
    `git rev-list -1 --before=@<timestamp> HEAD`.
  - Its paths are the tokens in its summary that name files existing in that repo.
  - It is listed when `git -C <repo> diff --name-only <commit> HEAD -- <paths>` is non-empty:
    id, age, task, changed paths, summary (`age_days` in JSON).
  - Memories that name no file, or whose repo is gone, are not listed. This is read-only and makes
    no LLM call.
- **`blast mem retire ID [--reason]`** maps to `supersede_memory(ID, None, reason)`.
  **`blast mem replace ID TEXT`** maps to `push_memory(TEXT, supersedes=[ID])`. A person or an agent
  works through the `mem stale` list with these two commands.
- **Dry runs see the real store.** `JsonlSink.related` queries the home's memories read-only, so a
  dry run deduplicates and supersedes the same way a real run would.

## Scenarios

| Case | Result |
|---|---|
| A turn edits `_flag()` | The writer drops "`_flag` returns …"; it would keep "status words show the run setting, not derived labels, because …" only if the turn gave that reason |
| `e_a0fb775bb557` (old) | `mem stale` lists it with `blast/cli/__init__.py`, `blast/cli/style.py`; `mem retire e_a0fb775bb557` |
| `e_5cd8bb8760b9` | Not written under the new rule (machine-specific). If it is already stored, `mem stale` lists it via `tests/test_cli.py`; `mem replace` keeps only "use `uv run pytest`" |
| A user preference naming no file | Never listed; only a later write or `mem retire` ends it |
| No stale memories | `mem stale` prints `no stale memories` |

## Simplifications

- No freshness status, no `VERIFY` record, no verifier engine, no read-time markers or ranking change.
  If the `mem stale` list grows faster than people work through it, revisit this.
- `JsonlSink.related` returning `[]` is removed.
