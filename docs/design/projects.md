# Design: Projects — partitioned working memory, shared long-term memory

**Status:** Implemented (2026-10-18) · **Code:** [`blast/projects.py`](../../blast/projects.py), [`blast/core.py`](../../blast/core.py), [`blast/cli.py`](../../blast/cli.py), [`blast/server.py`](../../blast/server.py) · **Tests:** [`tests/test_projects.py`](../../tests/test_projects.py), [`tests/test_dashboard.py`](../../tests/test_dashboard.py) · **Summary in:** [`ARCHITECTURE.md` §2.1](../../ARCHITECTURE.md)

## 1. Problem

Before this change one `$BLAST_HOME` held exactly one blackboard, one task queue, one `refs/` directory and the long-term memory (LTM). Separating work by repo or project left two options, both bad:

| Option | What breaks |
|---|---|
| One home per project (pin `BLAST_HOME` per repo) | LTM is split, so a learning from one repo is invisible to the next. The server and dashboard serve one home, so you need one server per project. Hooks see one home. |
| One shared home | Every project's topics land on one board. The `SessionStart` hook lists all of them as context. Every write replays the whole file under one lock. `bb ls` and the "only open topic" shortcut stop working once two projects each have a topic open. |

LTM already has a scope, `(workspace, repo)`; the blackboard had none. `ARCHITECTURE.md` listed a `project_id` parameter on `push_event` that nothing populated.

## 2. Goals and non-goals

**Goals**

1. Each project's blackboard, task queue and companion files are isolated from every other project's.
2. LTM stays one store, so learnings carry across projects, and a project can read narrowly (its own scope) or broadly (its workspace, or everything).
3. Agents get the right board without configuration in the common case: work in a repo, get that repo's board.
4. It is never ambiguous which board a write goes to. A wrong guess is worse than a refusal.
5. Existing homes migrate without rewriting a single record.
6. One server and one dashboard serve every project of a home.

**Non-goals**

- Access control between projects. Every agent that can reach the home can pass `--project` for any project; isolation here prevents accidents, not misuse.
- Renaming or deleting projects (§11).
- Cross-machine homes. Roots are absolute paths on one machine (§11).
- A hierarchy above projects. "Workspace" is an attribute of a project, not a container (§4.1).

## 3. Layout

```
$BLAST_HOME/
  events.jsonl  events.vecs.f32  MEMORY.md     LTM: one store, scoped by (workspace, repo)
  projects/
    .lock                                      flock for registry changes
    <id>/
      project.json                             registration (the only mutable file)
      blackboard.jsonl                         this project's board (append-only, schema unchanged)
      tasks.jsonl                              this project's task queue (append-only, schema unchanged)
      refs/                                    this project's companion files
```

`project.json`:

```json
{"id": "blast", "name": "blast", "workspace": null, "repo": "blast",
 "roots": ["/Users/D067954/Claude/blast"], "created": 1792303530.22}
```

Project ids match `^[a-z0-9][a-z0-9._-]{0,63}$`, so they are safe as directory names, in URLs, and as the `<project>:` prefix of a ref.

## 4. Decisions

### 4.1 One level: project is the partition, workspace is an attribute

A project carries `workspace` and `repo`, which together are its default LTM scope. There is no `workspaces/<w>/projects/<p>/` hierarchy.

*Why:* this maps directly onto the LTM's existing `(workspace, repo)` scope instead of inventing a second scoping system. A project can move to another workspace by editing one field, without moving files. "Everything in this workspace" is a read-time filter (`--scope workspace`), which is all a hierarchy would have bought.

*Rejected:* two-level directories. Every path, the resolution rules and the dashboard picker get deeper, and moving a project between workspaces becomes a directory move with ref-rewriting implications.

### 4.2 Physical partition, not a `project` field in one log

Each project has its own `blackboard.jsonl` and `tasks.jsonl`.

*Why:*
- **Isolation by construction.** A record can't land on the wrong board because of a missing or wrong field, and a filter bug can't leak another project's topics into a turn's context.
- **Locks and replays scale with the project, not the home.** Every board write replays its file under `LOCK_EX`; with one shared file, every project would pay for every other project's history.
- **Unchanged schemas.** No record type gains a field, legacy-record fallbacks stay as they are, and the replay code didn't change.
- **Operational simplicity.** Archiving a project is a directory move; inspecting one is `cat` on one file.

*Rejected:* a `project` field on every record, with filtering at replay. Cheaper to add, but it turns isolation into a property every reader must remember to enforce. It also made `bb ls`, the hooks and the dashboard each responsible for filtering.

### 4.3 Explicit registration; refuse instead of defaulting

Projects are registered with `blast project init <id>`. A blackboard or task call with no resolvable project raises `NoProjectError`; there is no "default" project.

*Why:* the failure we are preventing is silent mixing. If unregistered directories fell back to a default board, two unregistered repos would share it, which is exactly the shared-home problem again, just harder to notice. A refusal is loud, and its message says how to fix it.

*Rejected:* auto-creating a project from the git root on first use. It is convenient, but it turns every stray `cd` into a new project, picks ids nobody chose, and can't tell a monorepo subdirectory from a separate project.

LTM-only use doesn't need a project: an unbound engine can push and query memories.

### 4.4 Resolution order

1. Explicit: `--project ID` on the CLI (before or after the subcommand), `BlastEngine(project="ID")` in Python.
2. `$BLAST_PROJECT`.
3. The current directory: the registered project whose **deepest** root contains it (CLI and hooks only; the library does not look at the cwd).

Roots are resolved absolute paths. A root belongs to one project, but nested roots are allowed: a monorepo can register `~/src/mono` as `mono` and `~/src/mono/services/billing` as `billing`, and the deeper match wins. Parent matching is per path component, so `/repo2` is not inside `/repo`.

`BlastEngine(project="")` is explicitly unbound, which bypasses `$BLAST_PROJECT`; the hooks use it so a pinned project can't hide the others.

*Why the library ignores the cwd:* Python callers already pass state explicitly, and the cwd of a long-running worker is incidental. Env vars are the shared mechanism, just as `BLAST_HOME` already was.

### 4.5 The task queue is partitioned too

`tasks.jsonl` lives in the project, next to the board.

*Why:* tasks are spawned from topics (spikes) and carry project-local ids. A shared queue would need a project filter on every claim, which is the same problem as §4.2.

*Consequence:* a worker claims from one project. A pool of workers serving several projects runs one claim loop per project (or one engine per project via `for_project`).

### 4.6 LTM stays shared; the project supplies the default scope (single or multi-repo)

Learnings written by `resolve_topic` and `complete_task` are stamped with the project's `workspace` and primary `repo` unless the learning names its own (`--repo`), plus `project_id` (the record field already existed). A project also carries `repos` (populated via repeatable `--repo` on `blast project init` or `blast project add-repo <id> <repo ...>`), supporting a dedicated **work directory** (`~/work/auth-v2`) that touches several git repositories without symlinks or repo ownership conflicts. On the read side, the CLI defaults to the project's scope:

| `--scope` | Filter |
|---|---|
| `project` (default inside a project) | `workspace = project.workspace`, `repo in project.repos` |
| `workspace` | `workspace = project.workspace` |
| `all` (default outside a project) | none |

Explicit `--workspace` / `--repo` always win. `bb show --ltm` uses the project scope.

LTM keeps its existing scope semantics: dedup (`skip_exact`, `find_similar_memories`) runs within `(workspace, repo)`, and `None` is a wildcard on reads. Two projects that share a repo share its memories, which is intended. `project_id` is recorded for provenance and is not a filter.

`repos` defaults to the root directory names at `init`, which matches how memories were already scoped (the existing `blast` memories have `repo: "blast"`).

### 4.7 Ids are per project, so learning ids include the project

Topic, entry and task ids are unique only within a project. Entry ids are random (`b_<8hex>`), so collisions across projects are harmless: refs are resolved within the project, and cross-project refs are qualified (§4.8). Topic ids, however, can be chosen by the caller (`bb declare --topic design`), and task ids always are.

**This is a correctness issue, not cosmetic.** `deterministic_learning_id(source_id, idx, resolve_seq)` makes Phase-1 learning pushes idempotent across a crash. It used to be keyed on the topic or task id alone. If two projects resolve a topic named `design`, they derive the same ids, and the second project's `push_event(..., exist_ok=True)` returns the first project's memory id. Its learnings are skipped silently and its `RESOLVE_TOPIC` cites another project's memories. The seed is now `"<project>/<topic or task id>"` (`BlastEngine._learning_source`). `test_learnings_are_scoped_to_the_project_and_do_not_collide` covers this.

### 4.8 Refs

| Ref | Resolves in |
|---|---|
| `b_...` | this project's board |
| `refs/<file>` and other relative paths | this project's directory (traversal out of it is refused) |
| `e_...` | shared LTM |
| `MEMORY.md` | shared LTM view (rendered from the home root) |
| `<project>:<any of the above>` | another project of the same home |

Because `refs/` moved with its board, every existing `refs/...` string in old records still resolves after migration.

*Why `:` and not `/`:* `<project>/b_...` cannot be told apart from a relative path (`benchmarks/ltm_eval.py`). A project id never contains `:`, and relative paths in practice don't.

### 4.9 Hooks

- **SessionStart** resolves the project from the hook input's `cwd` (else `$CLAUDE_PROJECT_DIR`, else the process cwd), honouring `$BLAST_PROJECT`, and lists only that project's open topics. It stays silent when no project matches, except for a one-line migration hint when the home still has a pre-project board.
- **Stop / SubagentStop** checks **every** project. It matches entry ids from the transcript, which is cheap. A session can write to another project with `--project`, so checking only the cwd project would let it walk away from an unfinished turn. The block reason names the project (`b:t_x`) and includes `--project` in the suggested commands.

Both still fail open, and the stop hook still blocks at most once per stop.

### 4.10 Server and dashboard

One `blast-server` serves all projects of its home:

```
GET  /api/projects              [{id, name, workspace, repo, roots, open_topics}], legacy_board
GET  /api/state?project=ID      that project's topics + its refs/*.md + the shared MEMORY.md
GET  /api/live?project=ID       SSE refresh on that project's blackboard.jsonl
POST /api/topics/extend-budget  {"project", "topic", ...}
POST /api/topics/resolve        {"project", "topic", ...}
```

`project` may be omitted while the home has exactly one project; with several it is a 400, never a guess. An empty home returns an empty state, not an error, so the dashboard renders.

The dashboard has a project picker next to the wordmark (open-topic counts per project). The choice is kept in `?project=` (linkable) and in localStorage. Switching resets topic and file state and reconnects the SSE stream. Responses from an earlier project are discarded (request counter), so a slow fetch can't paint the wrong board. Files are replaced, not merged, so one project's refs never show in another.

### 4.11 Migration

`blast project migrate <id> [--root DIR]` moves a pre-project home's root `blackboard.jsonl`, `tasks.jsonl` and `refs/*` into `projects/<id>/`:

- **Rename, never rewrite** (`os.replace`), so records are byte-identical and `refs/...` paths stay valid.
- The board and queue are renamed while holding the old file's `LOCK_EX`, so no writer is mid-append. A writer that already opened the old path appends to the same inode, which is now the project's file.
- It creates the project if needed, and refuses to merge into a project that already holds board, task or ref data.
- Empty legacy files are left alone and ignored. Non-board files (`id_map.json`, `*.bak`, `refs/__pycache__/`) stay where they are.

Until a home is migrated, `bb` commands refuse with a migrate hint, the session-start hook prints the hint, and `blast-server` logs it.

`test_blast_home` was migrated to project `blast` (root `/Users/D067954/Claude/blast`) after a rehearsal on a copy: the board sha256 was unchanged and all 12 topics and their refs resolved.

## 5. API

```python
from blast import BlastEngine
from blast.projects import init_project, resolve_project, list_projects, migrate_legacy

init_project(home, "infra", roots=["~/src/infra"], workspace="/ws/platform", repo="infra")

eng = BlastEngine(project="infra")        # or $BLAST_PROJECT; project="" = LTM only
eng.declare_topic(...)                    # writes projects/infra/blackboard.jsonl
other = eng.for_project("blast")          # sibling engine, same home and embedder
eng.resolve_ref("blast:b_16733e7a")       # cross-project read
eng.blackboard_file, eng.tasks_file, eng.refs_dir, eng.project_dir   # raise NoProjectError when unbound
```

CLI additions: `blast project init | ls | show | add-root | migrate`, a global `--project`, `mem query --scope`, and `setup claude --project` (pins `BLAST_PROJECT` in `settings.local.json`). `setup claude` now warns when no project claims the repo.

## 6. Concurrency and crash safety

- Board and task writes keep their per-file `flock` discipline; they now lock a per-project file.
- Registry changes (`init`, `add-root`, `migrate`) serialise on `projects/.lock`. `init` creates the project directory with `mkdir` (atomic), and `project.json` is written to a temp file and `os.replace`d.
- `project.json` is the one mutable file in the system. It is configuration, not history, so it doesn't need an append-only log. A reader that hits a half-written or hand-broken `project.json` skips that project instead of failing the listing.
- LTM is unchanged: `events.jsonl` and its sidecar are still single files under the home, shared by all projects.

## 7. Compatibility

| Area | Change |
|---|---|
| Python | **Breaking:** blackboard and task calls need `project=` or `$BLAST_PROJECT`; an unbound engine raises `NoProjectError`. LTM calls are unchanged. `blackboard_file`, `tasks_file` and `refs_dir` are now properties. |
| On disk | Pre-project homes need `blast project migrate` once. `BlastEngine` no longer creates `blackboard.jsonl` or `tasks.jsonl` at the home root. |
| CLI | `bb` commands require a project. Output gained the project id in a few places (`bb ls` empty message, hook text). |
| HTTP | `project` param or body field; required when a home has more than one project. |
| Learning ids | Now seeded with the project. Only a Phase-1 crash that straddles the upgrade could re-push a learning under a new id. |
| `replay_blackboard` | New optional `memory_md` argument; the shared `MEMORY.md` no longer sits next to a project's `refs/`. |

## 8. Testing

183 passed, 4 skipped (157 before). Existing board and task tests run against a registered `test` project via `fakes.bound_engine`. New coverage:

- **Registry:** id validation, root ownership, nested roots, deepest-root-wins, component-wise parent matching, resolution order flag > env > cwd, unbound engine semantics (including rejection of relative file refs), `project=""`.
- **Isolation:** same topic id on two boards, tasks not claimable across projects, refs and path traversal confined to the project.
- **Cross-project refs,** rejection of chained `<p1>:<p2>:<ref>` prefixes, and `MEMORY.md` from any project.
- **LTM scope:** stamping, explicit override, task learnings, and the learning-id collision regression.
- **Migration:** byte-identical move, refs still resolve, refusal into a busy project without mutating its roots, empty legacy placeholder cleanup, `nothing to migrate`.
- **CLI:** refusal outside a project, the init → show → declare → ls lifecycle, `--root .` repo name derivation, `--project` before and after the subcommand, unknown project, `mem query` scopes, migrate.
- **Hooks:** session-start scoped to the cwd project (including fallback when `$BLAST_PROJECT` is stale), silent elsewhere, migrate hint; stop hook finds an unfinished turn in another project.
- **Setup:** pin validation and the unregistered-root warning.
- **Server & Dashboard:** `/api/projects`, ambiguity → 400, unknown → 404, per-project state and refs, cross-project markdown ref loading in `replay_blackboard`, unturned `EXTEND_BUDGET` / `RESOLVE_TOPIC` turn bucketing, writes land only in the named project, empty home.
- **Dashboard (manual, headless Chromium):** switching, `?project=` persistence across reload, empty-project rendering.

## 9. Changes from the initial proposal

| Proposed | Built | Why |
|---|---|---|
| A separate `Blackboard` class via `engine.board(id)` | `BlastEngine` bound to a project; `for_project(id)` | `resolve_topic` and `complete_task` write LTM, so a board object needs the engine anyway; binding kept the API and every existing method intact. |
| Cross-project refs as `<project>/b_...` | `<project>:b_...` | `/` is ambiguous with relative paths. |
| `blast migrate` | `blast project migrate` | Groups with the other project commands. |
| Switch the dashboard to the engine's replay | Not done | Out of scope here (§11). |

## 10. Alternatives considered for agent ergonomics

- **Requiring `--project` on every command.** Explicit, but agents would carry an id through every call and copy it wrong. Cwd resolution covers the common case, and the skill tells agents to stop and ask, not pass `--project`, when no project matches.
- **Defaulting `BLAST_PROJECT` in `setup claude`.** Pinning is available (`--project`) but not the default: a pinned project overrides the cwd, which surprises people when the same `.claude/` is used from a nested repo.

## 11. Known limitations and follow-ups

1. **Dashboard replay drift.** `dashboard.replay_blackboard` still re-implements state derivation separately from `BlastEngine._load_blackboard` (flagged in the earlier blackboard review). Switching the dashboard to the engine's replay would remove the drift.
2. **No rename or delete.** Renaming would break `<project>:` refs in other projects' records, and append-only logs can't be rewritten. A rename would need an alias entry in `project.json`; deletion is a manual directory move today.
3. **Roots are machine-local absolute paths.** A home synced across machines resolves by `$BLAST_PROJECT` only. Matching is by string on resolved paths, so a case-insensitive filesystem reached with different casing will not match.
4. **Stop-hook cost** grows with projects × board size, since it replays every board on each stop. That's fine at current sizes; it could be bounded later to projects with a pending action or a recent mtime.
5. **No access control.** Any agent can pass `--project`. If projects ever need protection from each other, it has to come from separate homes or OS permissions, not this layer.
6. **Leftovers in `test_blast_home`:** `blackboard.jsonl.bak` and `id_map.json` remain at the home root as non-board historical artefacts. They are inert.
