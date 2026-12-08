# Long-term memory freshness: implementation plan

**[DONE]**

代码依据：[blast/core/freshness.py](../../blast/core/freshness.py) · [blast/cli/parser.py](../../blast/cli/parser.py) · [blast/server.py](../../blast/server.py)。

Design: [ltm-freshness.md](./ltm-freshness.md).

## Phase 1: write less, record the source

**[DONE]**

- `blast/prompts/pipeline/writer.md`: add the "no current-code snapshots, no machine-specific facts"
  rule to Decision Criteria.
- `blast/pipeline/stages.py`:
  - `MemorySink.write` sets `payload.source = {repo, commit, task, item}` from the turn (git calls
    with a timeout; commit is selected at the turn's `ended` time for backlog replay), and sets
    record `repo` to the basename of `source.repo`.
  - `JsonlSink.related` queries the home read-only (`build_pipeline` passes `home`).
- `blast/extract/extractor.py`: copy `$BLAST_TASK` / `$BLAST_ITEM` onto `session.started` and
  `turn.extracted` (`task`, `item`).
- `blast/cli/report.py`: `bb resolve` learnings get `payload.source` from the caller's cwd and the
  task being resolved.
- Tests (`tests/test_pipeline.py`):
  - A turn whose cwd is in a temp git repo yields `source.repo`/`source.commit` for that repo.
  - In a two-repo project, the record `repo` is the second repo when the turn ran there.
  - `task`/`item` from the turn are carried into `source`.
  - A dry-run writer is shown existing memories.

## Phase 2: `mem stale`, `mem retire`, `mem replace`

**[DONE]**

- `blast/core/freshness.py`: `find_stale_memories(records, project)` uses the git logic from the
  design; the CLI supplies the active, repo-scoped records.
- `blast/cli/misc.py` and `blast/cli/parser.py`: `mem stale [--json]`, `mem retire ID [--reason]` and
  `mem replace ID TEXT` next to `mem query`.
- Tests (`tests/test_cli.py`) use a temp repo with commits A and B, where B edits `x.py`:
  - A memory naming `x.py` at A is listed; one naming `y.py` is not; one naming no file is not.
  - `retire` makes the memory `DEPRECATED`; `replace` supersedes it.
- Verify: `uv run pytest -q tests/test_pipeline.py tests/test_cli.py -k "mem or pipeline"`.

## Phase 3: worktree provenance and the dashboard list

**[DONE]**

- `blast/core/freshness.py`: `memory_source` records the main repo for a linked worktree
  (`main_root`); `existing_root` maps a removed `<repo>/.worktrees/<task>` to `<repo>`;
  `records_for_project`; `find_stale_memories` reads the file list and diff once per (repo, commit).
- `blast/core/memory.py`: `replace_memory`, used by `mem replace` and the server.
- `blast/server.py`: `GET /api/memories`, `POST /api/memories/retire`, `POST /api/memories/replace`.
- `blast/static/app/memory-panel.js` (preloaded in `dashboard.html`, CSS `.mem*` there), rendered by
  `SettingsPage`.
- Tests: `tests/test_freshness.py` (worktree source, removed worktree), `tests/test_server.py`
  (`-k memories`: project scoping, bulk retire with a foreign id, replace keeps scope and source,
  503 without a model).
- Verify: `uv run pytest -q tests/test_freshness.py tests/test_server.py tests/test_cli.py tests/test_dashboard.py`;
  in the verify-blast sandbox (`start --embed`), seed memories, open `?project=demo#t1?view=settings`,
  edit a stale one, bulk-retire two, retire the last one (empty state), and check one `/api/memories`
  request per load.
