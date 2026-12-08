# Design: Projects — partitioned working memory, shared long-term memory

**[PARTIAL]**（项目分区已实现，项目重命名和跨项目引用别名仍未提供。）

代码依据：[blast/core/projects.py](../../blast/core/projects.py) · [blast/core/blackboard.py](../../blast/core/blackboard.py)。

**Initial release:** Implemented (2026-10-18); per-task layout is in use. The generation cutover is recorded in [`projects-plan.md`](projects-plan.md) · **Code:** [`blast/core/projects.py`](../../blast/core/projects.py), [`blast/core/engine.py`](../../blast/core/engine.py), [`blast/cli/__init__.py`](../../blast/cli/__init__.py), [`blast/server.py`](../../blast/server.py) · **Tests:** [`tests/test_projects.py`](../../tests/test_projects.py), [`tests/test_dashboard.py`](../../tests/test_dashboard.py) · **Summary in:** [`ARCHITECTURE.md` §2.1](../../ARCHITECTURE.md)

## 1. Problem

Before this change one `$BLAST_HOME` held exactly one blackboard, one `refs/` directory and the long-term memory (LTM). Separating work by repo or project left two options, both bad:

| Option | What breaks |
|---|---|
| One home per project (pin `BLAST_HOME` per repo) | LTM is split, so a learning from one repo is invisible to the next. The server and dashboard serve one home, so you need one server per project. Hooks see one home. |
| One shared home | Every project's tasks land on one board. Startup context can list unrelated projects' tasks. Every write replays the whole file under one lock. `bb ls` and the "only open task" shortcut stop working once two projects each have a task open. |

LTM already has a `repo` scope; the blackboard had none. `ARCHITECTURE.md` listed a `project_id` parameter on `push_event` that nothing populated.

## 2. Goals and non-goals

**[DONE]**

**Goals**

1. Each project is isolated from every other project, and each task from every other task: a task's records, settings and companion files live in one directory.
2. LTM stays one store, so learnings carry across projects, and a project can read narrowly (its own repo(s)) or broadly (everything).
3. Agents get the right board without configuration in the common case: work in a repo, get that repo's board.
4. It is never ambiguous which board a write goes to. A wrong guess is worse than a refusal.
5. No record is ever rewritten: a home whose records the code no longer reads is archived whole (§4.11).
6. One server and one dashboard serve every project of a home.

**Non-goals**

- Access control between projects. Every agent that can reach the home can pass `--project` for any project; isolation here prevents accidents, not misuse.
- Renaming or deleting projects (§11).
- Cross-machine homes. Roots are absolute paths on one machine (§11).
- A hierarchy above projects (§4.1).

## 3. Layout

**[DONE]**

```
$BLAST_HOME/
  events.jsonl  events.vecs.f32  MEMORY.md     LTM: one store, scoped by repo
  projects/
    .lock                                      flock for registry changes
    <id>/
      project.json                             registration
      tasks/
        t<n>/                                  one task: everything it owns (§4.2)
          board.jsonl                          its records (append-only)
          settings.json                        its state and how it runs (core/settings.py)
          refs/                                its companion files
```

An archived home (`~/.blast-v<N>`, §4.11) keeps the layout of its generation. Generation 1 had one `blackboard.jsonl` and one `refs/` per project, with only `tasks/<t>/settings.json` per task.

`project.json`:

```json
{"id": "blast", "name": "blast", "repo": "blast", "repos": ["blast"],
 "roots": ["/Users/D067954/Claude/blast"], "created": 1792303530.22}
```

Project ids match `^[a-z0-9][a-z0-9._-]{0,63}$`, so they are safe as directory names, in URLs, and as the `<project>:` prefix of a ref.

## 4. Decisions

**[DONE]**

### 4.1 One level: project is the partition, `repos` is its LTM scope

**[DONE]**

A project carries `repos` (and `repo`, its primary/first entry), which is its default LTM scope. There is no container hierarchy above `projects/<p>/`.

*Why:* this maps directly onto LTM's `repo` scope instead of inventing a second scoping system. A single-repo project has `repos: ["<repo>"]`; a multi-repo work directory (`~/work/auth-v2`) lists every repo it touches (`repos: ["gateway", "auth-service"]`).

### 4.2 Physical partition: a directory per project, a directory per task

**[DONE]**

Each project has its own directory. Each task in it has its own directory, which holds everything the task owns: its records (`board.jsonl`), its state and run settings (`settings.json`) and its companion files (`refs/`).

*Why:*
- **Isolation by construction.** A record can't land on the wrong board because of a missing or wrong field, and a filter bug can't leak another project's or another task's records into a turn's context.
- **Locks scale with the task.** A write locks and replays only its task's board, so writes on different tasks never wait on each other.
- **One task, one place.** A task's history is `cat tasks/t44/board.jsonl`, not a grep over its project's whole history. Archiving or deleting a task, or a project, is a directory move.
- **No record changes.** Every record already names its task, and so does every message and event id (`t47.3`, `t47#83`), so an id says which file holds it.

*Rejected:*
- A `project` or `task` field on records in one shared log, filtered at replay. It is cheaper to add, but it turns isolation into a property every reader must remember to enforce, and it made `bb ls`, the hooks and the dashboard each responsible for filtering.
- One board per project (generation 1). Every write locked and replayed every task of the project, and reading one task meant filtering the whole project file. Settings and refs already lived per task, but the records did not.

Readers of a whole project (`bb ls`, the dashboard, the scheduler) read every task's board. That is the same number of bytes as one project file: at the first cutover, blast's 47 tasks were 2.5 MB, and folding them took 15 ms.

### 4.3 Explicit registration; refuse instead of defaulting

**[DONE]**

Projects are registered with `blast project init <id>`. A blackboard or task call with no resolvable project raises `NoProjectError`; there is no "default" project.

*Why:* the failure we are preventing is silent mixing. If unregistered directories fell back to a default board, two unregistered repos would share it, which is exactly the shared-home problem again, just harder to notice. A refusal is loud, and its message says how to fix it.

*Rejected:* auto-creating a project from the git root on first use. It is convenient, but it turns every stray `cd` into a new project, picks ids nobody chose, and can't tell a monorepo subdirectory from a separate project.

LTM-only use doesn't need a project: an unbound engine can push and query memories.

### 4.4 Resolution order

**[DONE]**

1. Explicit: `--project ID` on the CLI (before or after the subcommand), `BlastEngine(project="ID")` in Python.
2. `$BLAST_PROJECT`.
3. The current directory: the registered project whose **deepest** root contains it (CLI and hooks only; the library does not look at the cwd).

Roots are resolved absolute paths. A root belongs to one project, but nested roots are allowed: a monorepo can register `~/src/mono` as `mono` and `~/src/mono/services/billing` as `billing`, and the deeper match wins. Parent matching is per path component, so `/repo2` is not inside `/repo`.

`BlastEngine(project="")` is explicitly unbound, which bypasses `$BLAST_PROJECT`; the hooks use it so a pinned project can't hide the others.

*Why the library ignores the cwd:* Python callers already pass state explicitly, and the cwd of a long-running worker is incidental. Env vars are the shared mechanism, just as `BLAST_HOME` already was.

### 4.6 LTM stays shared; the project supplies the default scope (single or multi-repo)

**[DONE]**

Learnings written by `resolve_task` and `complete_task` are stamped with the project's primary `repo` unless the learning names its own (`--repo`), plus `project_id` (the record field already existed). A project also carries `repos` (populated via repeatable `--repo` on `blast project init` or `blast project add-repo <id> <repo ...>`), supporting a dedicated **work directory** (`~/work/auth-v2`) that touches several git repositories without symlinks or repo ownership conflicts. On the read side, the CLI defaults to the project's scope:

| `--scope` | Filter |
|---|---|
| `project` (default inside a project) | `repo in project.repos` |
| `all` (default outside a project) | none |

Explicit `--repo` always wins. `bb show --ltm` uses the project scope.

LTM keeps its existing scope semantics: dedup (`skip_exact`, `find_similar_memories`) runs within `repo`, and `None` is a wildcard on reads. Two projects that share a repo share its memories, which is intended. `project_id` is recorded for provenance and is not a filter.

`repos` defaults to the root directory names at `init`, which matches how memories were already scoped (the existing `blast` memories have `repo: "blast"`).

### 4.7 Ids are per project, so learning ids include the project

**[DONE]**

Task ids are `t<n>`, numbered per project, and message and event ids name their task (`t12.3`, `t12#3`). The same id therefore exists in several projects: refs resolve within the project, and cross-project refs are qualified (§4.8).

A number is claimed by creating its directory: `mkdir tasks/t<n>`, with n one past the highest existing directory, retried with the next n if another declare got there first. `mkdir` is atomic, so two declares never share a number, and no project lock is needed. `--task t<n>` claims a given number while it is free; it exists to carry a task over at a cutover (§4.11). A hand-written name is refused, so a task's id and its directory name are always the same string.

**This is a correctness issue, not cosmetic.** `deterministic_learning_id(source_id, idx, resolve_seq)` makes Phase-1 learning pushes idempotent across a crash. It used to be keyed on the task id alone. If two projects each resolve their `t5`, they derive the same ids, and the second project's `push_event(..., exist_ok=True)` returns the first project's memory id. Its learnings are skipped silently and its `RESOLVE_TASK` cites another project's memories. The seed is now `"<project>/<task or task id>"` (`BlastEngine._learning_source`). `test_learnings_are_scoped_to_the_project_and_do_not_collide` covers this.

<a id="typed-refs"></a>

### 4.8 Refs

**[DONE]**

Every `refs` entry on `TASK_CREATED`, `ITEM` (source/context references) and message records (`REPORT`, etc.) is a typed object `{"type": ..., "value": ...}` with optional `"relation"` (e.g. `"spec"`, `"follow-up"`, `"replaces"`), omitted when plain context:

| `type` | `value` example | Resolves in |
|---|---|---|
| `file` | `docs/design/projects.md`, `refs/t12/t12.3-handoff.md`, `MEMORY.md` | repo-relative file in the project root, `tasks/<task>/refs/<file>` (traversal refused), or shared LTM view `MEMORY.md` |
| `task` | `t12`, `blast:t12` | task `t12` in this project (or another project of the same home) |
| `record` | `t12.3`, `t12#3`, `blast:t12.3` | the board of task `t12` in this project (or another project) |
| `memory` | `e_a1b2c3` | shared LTM |
| `pr` | `#128` | pull request reference |
| `commit` | `c053ee5` | git commit SHA |
| `url` | `https://...` | external URL |

CLI `--ref` parses shorthand strings at the write boundary (`t12` → `task`, `t12.3`/`t12#3` → `record`, `e_...` → `memory`, `https://...` → `url`, paths/`MEMORY.md` → `file`; explicit prefix when needed: `pr:128`, `commit:c053ee5`, `follow-up:t46`). Readers switch on `ref["type"]` instead of guessing from string syntax.

Every attachment the code writes names its task: `refs/<task>/<message id>-<suffix>.md`, or the copied file under its own name, and a run's diff is `refs/<task>/<item>.diff` (stored as `{"type": "file", "value": "refs/<task>/..."}`). An archived home resolves its own `refs/...` values through its tag (§4.11).

*Why `:` and not `/`:* a `/` prefix cannot be told apart from a path (`benchmarks/ltm_eval.py`). A project id never contains `:`, and paths in practice don't.

### 4.9 Startup context and hooks

**[DONE]**

- **Wrapped Claude sessions** resolve the project from the wrapper's cwd and append only that project's open tasks to Claude's system prompt. The wrapper preserves Claude's default system prompt and any caller-provided appended prompt.
- **SessionStart** remains available to other integrations and resolves the project from the hook input's `cwd` (else `$CLAUDE_PROJECT_DIR`, else the process cwd), honouring `$BLAST_PROJECT`; it stays silent when no project matches.
- **Stop / SubagentStop** checks **every** project. It matches message ids from the transcript, and since each id names its task, it reads only those tasks' boards. A session can write to another project with `--project`, so checking only the cwd project would let it walk away from an unfinished turn. The block reason names the project (`b:t_x`) and includes `--project` in the suggested commands.

Both still fail open, and the stop hook still blocks at most once per stop.

### 4.10 Server and dashboard

**[DONE]**

One `blast-server` serves all projects of its home:

```
GET  /api/projects              [{id, name, repo, repos, roots, open_tasks}]
GET  /api/state?project=ID      that project's tasks + their refs + the shared MEMORY.md
GET  /api/live?project=ID       SSE refresh when any task board of that project changes
POST /api/tasks/resolve        {"project", "task", ...}
```

`project` may be omitted while the home has exactly one project; with several it is a 400, never a guess. An empty home returns an empty state, not an error, so the dashboard renders.

The dashboard has a project picker next to the wordmark (open-task counts per project). The choice is kept in `?project=` (linkable) and in localStorage. Switching resets task and file state and reconnects the SSE stream. Responses from an earlier project are discarded (request counter), so a slow fetch can't paint the wrong board. Files are replaced, not merged, so one project's refs never show in another.

### 4.11 Generations: archive a home instead of reading old records

**[DONE]**

A home holds one generation of boards: records in the shapes the current code writes. The code reads only those shapes. It has no read path for a shape that no current write path produces.

A change that leaves records the new code would misread lands with a **cutover** to a new generation:

| Step | What happens |
|---|---|
| Tag | `board-v<N>` marks the last commit that reads generation N. |
| Archive | `blast-server` stops, and `$BLAST_HOME` moves whole to `~/.blast-v<N>`. Nothing in it is rewritten. |
| Merge | Code that only a new home can run, such as a layout change (generation 2's task directories, §4.2), merges now, while no server runs. The new home is created in the new layout, so no code moves files. |
| New home | It gets the files in the table below, the carried tasks are converted into it, and `blast-server` starts on it. |
| Delete | Every read path that exists only for a generation-N shape is deleted, with its tests and doc paragraphs. |

Until the next cutover, a schema change may read the shapes it replaces, as work-item-forms §4 does at fold. The cutover deletes those paths. Several changes can share one cutover.

| In the old home | In the new home |
|---|---|
| `projects/<id>/project.json` | copied (registration, no history) |
| everything else under `projects/<id>/` (boards, task settings, refs, backups) | archive only |
| LTM: `events.jsonl`, `events.vecs.f32`, `id_map.json`, `MEMORY.md`, `sessions/`, `bus/` | archive only. The new home starts with an empty LTM; when learnings are needed later, only LTM records are carried over. |
| `settings.json` | copied when present |
| `server.json`, `server.log`, `.scheduler.lock` | not copied (runtime state) |

- **Tasks are carried with their whole history, under their own numbers.** Each project carries its open tasks and its highest-numbered task, open or closed. Every message and event of a carried task goes over with its id, timestamp and author, in the new shapes, and so do its settings and its refs files. A number then names one task across generations, and an id names one record: `t46.3` in the new home is `t46.3` in the archive. `new_task_id` numbers every new task past the archive's highest, and `.worktrees/t<n>` never collides.
- **A one-off conversion script does the carrying, and nothing else knows old shapes.** The script lives with the cutover's notes, never in `blast/`. It maps each old field to its new place (for generation 2: `target` → `goal`; `ITEM.payload` → `goal`, `constraints` and `why`; a string `summary` → `{title, points}`; `refs/<name>` → `refs/<task>/<name>`) and refuses any record it cannot map, so nothing is dropped silently. It does not convert the state patches (`ITEM_UPDATED`). It regenerates them with the new code's replay of the transition table, so the stored state agrees with the records by construction (`tests/shadow.py` `check_board`).
- **Before converting**, no item is running, and an open task's worktree and branch are removed (any changes in them are merged or saved under another branch name), so the carried task makes a fresh worktree from the current `HEAD`. Open questions stay open as they were asked.
- **The archive is read through its tag**, and only read: no agents, no writes. Its server runs beside the new home's, on its own port, so the two boards can be compared side by side.

  ```
  git worktree add .worktrees/board-v1 board-v1
  BLAST_HOME=~/.blast-v1 uv run --project .worktrees/board-v1 blast bb show t44
  BLAST_HOME=~/.blast-v1 uv run --project .worktrees/board-v1 blast-server --port 8788 --no-agents --no-embed
  ```

- **Nothing in the code knows about generations.** There is no version field, no marker and no check. Newer code pointed at an archive misreads it, so the archive is only ever opened through its tag.

*Why:* read paths for old shapes pile up and never leave. Before the first cutover, a grep for legacy markers hits 105 lines in 19 files (vendored code excluded). Most of them are read paths for generation-1 records, in eight categories (`projects-plan.md`, Phase 3). Everyone who reads that code has to keep each of those branches in mind, and the tests that keep them alive build records that nothing writes. One cutover pays for any number of shape changes.

*Rejected:*
- Rewriting the old home's records into the new shapes in place. It edits an append-only log, and the board no longer shows what was written. Carried tasks are converted as copies; the archive keeps what was written.
- Carrying a task as a fresh declaration with a summary of its history. The dashboard loses the task's story, and its ids stop naming the same records in both homes.
- A version field and one upgrade step at load. The upgrade keeps every old shape forever. Some shapes also cannot be upgraded one record at a time: in an old `ITEM_UPDATED` patch, the keys of `form_values` are role fields or a container's child keys, depending on the item's role.
- New code that skips old records. Old tasks would disappear from the dashboard and the CLI.

*Accepted costs:* the new home starts with an empty LTM. Tasks that are not carried open only in the archive. Each cutover writes its own conversion script, and throws it away.

## 5. API

**[DONE]**

```python
from blast import BlastEngine
from blast.core.projects import init_project, resolve_project, list_projects

init_project(home, "infra", roots=["~/src/infra"], repo="infra")

eng = BlastEngine(project="infra")        # or $BLAST_PROJECT; project="" = LTM only
eng.declare_task(...)                    # claims projects/infra/tasks/t<n>/ and writes its board.jsonl
other = eng.for_project("blast")          # sibling engine, same home and embedder
eng.resolve_ref("blast:t16.3")            # cross-project read
eng.project_dir, eng.task_dir("t16")      # raise NoProjectError when unbound
```

CLI additions: `blast project init | ls | show | add-root | add-repo`, a global `--project`, `mem query --scope`, and `setup claude --project` (pins `BLAST_PROJECT` in `settings.local.json`). `setup claude` now warns when no project claims the repo.

## 6. Concurrency and crash safety

**[DONE]**

- A write takes `LOCK_EX` on its task's `board.jsonl`, and no write spans two tasks. A reader takes `LOCK_SH` on each board it reads, one board at a time, so it sees each task in a consistent state but not the whole project at one instant.
- Declaring claims its number with `mkdir tasks/t<n>` (§4.7), which needs no lock.
- Registry changes (`init`, `add-root`) serialise on `projects/.lock`. `init` creates the project directory with `mkdir` (atomic), and `project.json` is written to a temp file and `os.replace`d.
- `project.json` and each task's `settings.json` are the mutable files. They hold the current configuration and task state; the board keeps the history, so they don't need an append-only log ([board-messages-events.md](board-messages-events.md), Task state and settings). A reader that hits a half-written or hand-broken `project.json` skips that project instead of failing the listing.
- LTM is unchanged: `events.jsonl` and its sidecar are still single files under the home, shared by all projects.

## 7. Compatibility

**[DONE]**

| Area | Change |
|---|---|
| Python | **Breaking:** blackboard calls need `project=` or `$BLAST_PROJECT`; an unbound engine raises `NoProjectError`. LTM calls are unchanged. `project_dir` and `task_dir(task)` raise `NoProjectError` on an unbound engine. |
| On disk | One directory per task (§4.2); there is no board file at the project or home root. A home of an earlier generation is archived, not converted (§4.11). |
| CLI | `bb` commands require a project. Output gained the project id in a few places (`bb ls` empty message, hook text). |
| HTTP | `project` param or body field; required when a home has more than one project. |
| Learning ids | Now seeded with the project. Only a Phase-1 crash that straddles the upgrade could re-push a learning under a new id. |
| `replay_blackboard` | New optional `memory_md` argument; the shared `MEMORY.md` no longer sits next to a project's `refs/`. |

## 8. Testing

**[DONE]**

(count at 2026-10-18: 183 passed, 4 skipped.) Existing board and task tests run against a registered `test` project via `fakes.bound_engine`. New coverage:

- **Registry:** id validation, root ownership, nested roots, deepest-root-wins, component-wise parent matching, resolution order flag > env > cwd, unbound engine semantics (including rejection of relative file refs), `project=""`.
- **Task directories:** a declare claims `tasks/t<n>/`; two racing declares get two numbers; `--task t<n>` claims a free number and refuses a taken one or a hand-written name; writes on two tasks don't wait on each other; `refs/<task>/` resolves into the task's directory, and traversal is refused.
- **Isolation:** same task id in two projects, tasks not claimable across projects, refs and path traversal confined to the project.
- **Cross-project refs,** rejection of chained `<p1>:<p2>:<ref>` prefixes, and `MEMORY.md` from any project.
- **LTM scope:** stamping, explicit override, task learnings, and the learning-id collision regression.
- **CLI:** refusal outside a project, the init → show → declare → ls lifecycle, `--root .` repo name derivation, `--project` before and after the subcommand, unknown project, `mem query` scopes.
- **Hooks:** session-start scoped to the cwd project (including fallback when `$BLAST_PROJECT` is stale), silent elsewhere; stop hook finds an unfinished turn in another project.
- **Setup:** pin validation and the unregistered-root warning.
- **Server & Dashboard:** `/api/projects`, ambiguity → 400, unknown → 404, per-project state and refs, cross-project markdown ref loading in `replay_blackboard`, unturned `EXTEND_BUDGET` / `RESOLVE_TASK` turn bucketing, writes land only in the named project, empty home.
- **Dashboard (manual, headless Chromium):** switching, `?project=` persistence across reload, empty-project rendering.

## 9. Changes from the initial proposal

**[DONE]**

| Proposed | Built | Why |
|---|---|---|
| A separate `Blackboard` class via `engine.board(id)` | `BlastEngine` bound to a project; `for_project(id)` | `resolve_task` and `complete_task` write LTM, so a board object needs the engine anyway; binding kept the API and every existing method intact. |
| Cross-project refs as `<project>/<ref>` | `<project>:<ref>` | `/` is ambiguous with relative paths. |
| Switch the dashboard to the engine's replay | Not done | Out of scope here (§11). |

## 10. Alternatives considered for agent ergonomics

**[DONE]**

- **Requiring `--project` on every command.** Explicit, but agents would carry an id through every call and copy it wrong. Cwd resolution covers the common case, and the skill tells agents to stop and ask, not pass `--project`, when no project matches.
- **Defaulting `BLAST_PROJECT` in `setup claude`.** Pinning is available (`--project`) but not the default: a pinned project overrides the cwd, which surprises people when the same `.claude/` is used from a nested repo.

## 11. Known limitations and follow-ups

**[PARTIAL]**（缺少 rename、别名和 delete 入口，项目边界与已知限制见下文。）

1. **Dashboard replay drift.** `dashboard.fold_blackboard` projects state derivation separately from `BlastEngine._load_blackboard` (flagged in the earlier blackboard review). Switching the dashboard to the engine's replay would remove the drift.
2. **No rename or delete.** Renaming would break `<project>:` refs in other projects' records, and append-only logs can't be rewritten. A rename would need an alias entry in `project.json`; deletion is a manual directory move today.
3. **Roots are machine-local absolute paths.** A home synced across machines resolves by `$BLAST_PROJECT` only. Matching is by string on resolved paths, so a case-insensitive filesystem reached with different casing will not match.
4. **No access control.** Any agent can pass `--project`. If projects ever need protection from each other, it has to come from separate homes or OS permissions, not this layer.
