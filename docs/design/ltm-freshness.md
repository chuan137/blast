# Long-term memory freshness

**[PARTIAL]**（过时判定与修订已实现；会话主动取用记忆尚不成立，见 [Recall](#recall)。）

代码依据：[blast/core/freshness.py](../../blast/core/freshness.py) · [blast/core/memory.py](../../blast/core/memory.py)。

## Problem

A memory stays `ACTIVE` until a later write supersedes it (`_load_memories` in
`blast/core/memory.py`). Before source provenance was recorded, changing the referenced code could leave the memory silently stale. Replaying a backlog (`blast learn run --from-start`) makes this worse, because the
writer records how the code *was*.

Observed on the `extract` backlog: `e_a0fb775bb557` says `_flag()` returns `idle/running/paused`,
but `3013a08` renamed `idle` to `draft` and `58f5cd9` added `blocked`. `e_5cd8bb8760b9` says bare
`python` is not on PATH, which is machine-specific and false here. Both are snapshots of code or
environment, not knowledge.

## Core model

**[DONE]**

Long-term memory stays easy to maintain when it holds few, durable facts and stale ones are easy to
find and retire. There is no new state, record type or engine.

| Piece | What |
|---|---|
| **Write less** | The writer keeps only what code and git cannot tell: constraints, decisions with their *why*, postmortems, user preferences. It never stores what the code currently does. |
| **`payload.source`** | `{repo, commit, task?, item?}`: the git repo the turn actually worked in, the commit at the turn's end (or write time for manual learnings), and the blast task or item that produced the turn (if any). This is provenance only. |
| **`blast mem stale`** | Lists `ACTIVE` memories whose named files changed in `source.repo` since `source.commit` (git diff, computed on demand). |
| **`blast mem retire` / `mem replace`** | CLI over the existing `supersede_memory`: `DEPRECATED`, or superseded by a new text. |
| **Dashboard memory list** | The project Settings view (`#<task>?view=settings`), on its **Long-term memory** tab (beside **Project settings**), lists the project's `ACTIVE` memories with the same stale check, and retires (one or many) or edits (replace) them. |

```
write (durable facts only, + source) ──► ACTIVE ──► mem stale / dashboard (lists it) ──► retire | replace | leave it
```

## Mechanics

**[DONE]**

- **Writer rule** (`blast/pipelines/ltm/SKILL.md`). Drop a candidate that describes current code
  behaviour (signatures, return values, field names, labels, file layout): "the code is the source
  of truth". Also drop machine-specific facts (PATH, installed tools, local ports) unless the user
  stated them as a rule. Keep the reason behind a choice, never the choice's current spelling.
- **Source on write.** `MemorySink.write` and `bb resolve` learnings fill `payload.source`:
  - `repo`: the absolute path of the main working tree of the repo containing `cwd`
    (`git rev-parse --show-toplevel`; for a linked worktree such as `<repo>/.worktrees/t7`, the
    parent of `--git-common-dir`). In a multi-repo project the turn's `cwd` may be in a sub-repo or
    sibling repo, not the project root. Worktrees are removed after merge; their commits stay in
    the main repo.
  - `commit`: taken in the turn's own working tree: for captured turns,
    `git rev-list -1 --before=@<ended> HEAD`; for manual learnings, current HEAD. This keeps backlog
    replay anchored to the code at the time of the turn.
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
  - Each `ACTIVE` memory gets a base: `source.repo` + `source.commit`. A `source.repo` of the form
    `<repo>/.worktrees/<task>` (written before worktrees mapped to their main repo) resolves to
    `<repo>`. For older memories without a source, it uses the project root whose git-root basename
    matches the memory's `repo` and `git rev-list -1 --before=@<timestamp> HEAD`.
  - Its paths are the tokens in its summary that name files in that repo at the base commit.
  - It is listed when one of those paths is in `git -C <repo> diff --name-only <commit> HEAD`:
    id, age, task, changed paths, summary (`age_days` in JSON). The file list and the diff are read
    once per (repo, commit) and shared by the memories anchored there.
  - Memories that name no file, or whose repo is gone, are not listed. This is read-only and makes
    no LLM call.
- **`blast mem retire ID [--reason]`** maps to `supersede_memory(ID, None, reason)`.
  **`blast mem replace ID TEXT`** maps to `push_memory(TEXT, supersedes=[ID])`. A person or an agent
  works through the `mem stale` list with these two commands. Both share
  `MemoryMixin.replace_memory` (`blast/core/memory.py`) for the replacement, which keeps the old
  memory's category, `repo`, `project_id`, `task_id` and tags.
- **Dashboard** (`blast/static/app/memory-panel.js`, the **Long-term memory** tab of `SettingsTabs` in
  `settings-page.js`; the **Project settings** tab stays mounted while hidden, so unsaved edits survive a
  switch). It shows the memories of the project: `project_id` equal to the project, or no
  `project_id` and a `repo` in the project's `repos` (`records_for_project` in
  `blast/core/freshness.py`). Newest first; each row has summary, id, category, date, task, repo, tags
  and, when stale, "Possibly stale: <paths> changed". Filters: all / possibly stale. Selection: per row,
  all shown, or all stale. Actions: **Edit** (inline text, Save = replace), **Retire** (confirm click),
  **Retire selected** (optional reason, confirm click). Nothing is deleted from `events.jsonl`.

  | API | Body | Response |
  |---|---|---|
  | `GET /api/memories?project=P` | | `{project, memories: [{id, summary, category, tags, timestamp, author, repo, task, commit, stale: {changed_paths, commit} \| null}]}` |
  | `POST /api/memories/retire?project=P` | `{ids: [..], reason?}` | `{retired: [..], errors: {id: message}}`; an id not active in P is an error, the rest are retired |
  | `POST /api/memories/replace?project=P` | `{id, summary}` | `{id: new, replaced: old}`; 404 if `id` is not active in P, 503 without an embedding model (`--no-embed`) |

  A replacement made in the dashboard gets `payload.source` = the old memory's repo at its current HEAD
  and the old task, so it is anchored to the code the person just checked.
- **Dry runs see the real store.** `JsonlSink.related` queries the home's memories read-only, so a
  dry run deduplicates and supersedes the same way a real run would.

## Recall

**[PARTIAL]**

A stored memory reaches a session only when the session asks for it: `blast mem query`, the `mem`
tool, or `bb show --ltm`. Nothing is injected at session start. (The LTM pipeline's own
related-memory lookup only serves the writer.)

Observed in t207 with real sessions, one run per case:

| Session | Result |
|---|---|
| Interactive session, no `/lead` or `/blast`, task question only | Did not query blast memory |
| Same, asked to check long-term memory | Read Claude Code's own memory directory, not blast's |
| Same, asked to check blast's long-term memory | Queried in English and used the memory |
| SRT Explorer, task only | Did not query |
| SRT Explorer, asked to check long-term memory | Tried the shell and the board tool; both failed |

Not tested: a session after `/lead`, and an Explorer without SRT. One run per case shows the
behaviour exists, not how often it happens.

An SRT run has no memory access by policy: `blast.policy` sets `memory_ops=()` under `srt`
([blast/policy/engine.py](../../blast/policy/engine.py), lines 184-187) because the board gateway
serves no memory. The pipeline can still learn from such a run through its transcript copy.
Whether to add a read-only, project-scoped query to the gateway is undecided; it widens what the
sandbox can read.

Memories are written in English. With the default embedding model, a query drops Han characters
before matching; a query with no other words returns nothing, and `blast mem query` says to use
English.

## Scenarios

**[DONE]**

| Case | Result |
|---|---|
| A turn edits `_flag()` | The writer drops "`_flag` returns …"; it would keep "status words show the run setting, not derived labels, because …" only if the turn gave that reason |
| `e_a0fb775bb557` (old) | `mem stale` lists it with `blast/cli/__init__.py`, `blast/cli/style.py`; `mem retire e_a0fb775bb557` |
| `e_5cd8bb8760b9` | Not written under the new rule (machine-specific). If it is already stored, `mem stale` lists it via `tests/test_cli.py`; `mem replace` keeps only "use `uv run pytest`" |
| A user preference naming no file | Never listed; only a later write or `mem retire` ends it |
| No stale memories | `mem stale` prints `no stale memories`; the dashboard's "Possibly stale (0)" filter says `No possibly stale memories.` |
| A project with no memories | The dashboard list says `No memories for this project yet.` |
| A captured turn ran in the second repo of a project | Provenance identifies that repo and its commit at turn time, along with the task and item when available. A dry run reads existing memories for deduplication. |
| A linked worktree has since been removed | Stale lookup resolves the main repository and compares the referenced files against the recorded commit. |
| A bulk retire request contains one local and one foreign memory ID | Only the local memory is retired. The response identifies the foreign ID in `errors`; the foreign memory stays active. |
| Bulk retire of 2 memories, one already retired elsewhere | `retired` has one id, `errors` the other; the list reloads |

Regression coverage: [provenance and stale lookup](../../tests/test_freshness.py), [pipeline writes](../../tests/test_pipeline.py), and [project-scoped dashboard operations](../../tests/test_server.py). In the dashboard, verify that replacing a stale memory preserves its scope, retiring the last memory reveals the empty state, and the list makes one request per load.

## Simplifications

**[DONE]**

- No freshness status, no `VERIFY` record, no verifier engine, no read-time markers or ranking change.
  If the `mem stale` list grows faster than people work through it, revisit this.
- `JsonlSink.related` returning `[]` is removed.
