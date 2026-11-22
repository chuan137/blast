# Plan: generation 2 — task directories and the cutover

Design: [`projects.md`](projects.md), §4.2 (a directory per task), §4.7 (ids and numbers), §4.8 (refs) and §4.11 (generations). There are three phases, in order:

| Phase | What | Who | Merges |
|---|---|---|---|
| 1 | One directory per task | a worktree task | at the cutover (Phase 2, step 2.6): CLI and server run main, so merging earlier breaks the old home |
| 2 | Cutover: tag, archive, merge, new home, carry tasks, both servers | a person, or Claude with a go-ahead for each step, because it moves `~/.blast` | — |
| 3 | Delete the generation-1 read paths | a worktree task | after Phase 2, because this code misreads the archive |

Line numbers are as of `c053ee5`, so change the code each row names.

## Phase 1: one directory per task

Layout (projects.md §3): `projects/<id>/tasks/t<n>/{board.jsonl, settings.json, refs/}`. Nothing remains at the project root except `project.json`.

| # | Area | Change |
|---|---|---|
| 1.1 | Paths | `core/projects.py` `Project`: drop `blackboard_file` and `refs_dir` (:88-93). Add `task_dir(task)`, `board_file(task)` and `refs_dir(task)`, which give `tasks/<task>/`, its `board.jsonl` and its `refs/`. `ensure_files` (:101) creates `tasks/` only. `core/settings.py` `settings_path` (:36) takes the project directory; the file stays `tasks/<task>/settings.json`. `core/engine.py` exposes `task_dir` and drops `blackboard_file` / `refs_dir`. |
| 1.2 | Ids and numbers | `core/common.py`: `validate_task_id` accepts only `t<n>`. `new_task_id` becomes a claim: `mkdir tasks/t<max+1>`, retried on `FileExistsError`. `fold_task_numbers` (:171) and `state["numbers"]` go, because the number is the id. `declare_task` (`core/blackboard.py:556-570`) loses its hand-written-id branch: `--task t<n>` claims that directory, or refuses when it exists. Update the `--task` help in `cli/__init__.py`. |
| 1.3 | Load and write | `core/blackboard.py`: `_load_blackboard(f)` (:425) replays one task's board. `get_blackboard_state(task)` (:1661) reads one board, or every `tasks/*/board.jsonl` when no task is given. Every writer opens its task's board under `LOCK_EX` (`_load_for_write` :324, `_commit` :334, `_commit_many`, `set_task_settings` :1122, and the rest). `resolve_ref("t12.3")` (`core/engine.py:176`) opens t12's board. `link_task` (:635) checks that the other task's directory exists. Report any writer that would touch two tasks. |
| 1.4 | Refs | `cli/__init__.py` `_attach` (:526-559) writes into `refs_dir(task)` and returns `refs/<task>/<name>`. The task is the one in the message id `eid`; an `@file` already inside the task's `refs/` is cited in place. `agents/runner.py:581` keeps writing the string `refs/<task>/<name>.diff`, which now resolves into `tasks/<task>/refs/`. `engine.resolve_ref` maps `refs/<task>/<rest>` to `tasks/<task>/refs/<rest>` and refuses traversal and any other relative path. The dashboard's `_ref_sources`, `ref_listing`, `read_ref` and `read_ref_diff` (`dashboard.py:323-520`) and the server's ref endpoints (`server.py:389-461`) resolve the same way. |
| 1.5 | Whole-project readers | `dashboard.replay_blackboard` / `cached_fold` (`dashboard.py:138`; callers at `server.py:376-444`, `:590-599`) take the project and fold every task board, cached per file mtime. `/api/live` (`server.py:474`) refreshes when the mtime of any `tasks/*/board.jsonl` changes, or when a new task directory appears. `memory.recover_learnings` (`core/memory.py:468`) reads each task's board. The stop hook reads only the boards of the tasks whose ids the transcript cites. The scheduler reads the whole project, as `bb ls` does. |
| 1.6 | Tests | `tests/fakes.py` and the fixtures build boards per task. `tests/shadow.py` `check_board` runs on each `tasks/*/board.jsonl`, and `conftest.py` finds those under `tmp_path`. Add the cases of projects.md §8 under "Task directories". |
| 1.7 | Docs and prompts | Rename every mention of `blackboard.jsonl` and of a project-level `refs/`: `blast/skills/blast/SKILL.md`, `.claude/skills/blast/SKILL.md`, `ARCHITECTURE.md` §2.1, `blast/prompts/`, and `docs/design/*.md` (find them with grep). |

Status: built on branch `blast/t48`, not merged (it waits for Phase 2). Deviations from the rows, and why:

- 1.3: a launcher given to `claim_run` / `start_run` now receives `{task: state}` instead of every task's state. No launcher reads the other tasks, and a writer that read another board under its own lock could deadlock with a writer going the other way. `link_task` checks only that the other task's directory exists. No other writer touches two tasks.
- 1.4: the dashboard lists each task's `refs/*.md` as `refs/<task>/<name>` and shows the name as `<task>/<name>`.
- 1.6: `tests/integration/test_dashboard_dom.py` writes one board per task; `scripts/backfill_run_cost.py` walks each task board.
- `migrate_legacy` is untouched except that it creates the parent of each moved file; it still moves a pre-project `blackboard.jsonl` and `refs/` to the project root, a layout the new engine does not read. Phase 3 row 3.7 deletes it.

### Acceptance

- `grep -rn "blackboard_file" blast tests` prints nothing. Outside `docs/`, the string `blackboard.jsonl` remains only in the pre-project code that Phase 3 row 3.7 deletes.
- `uv run pytest -q` and `uv run pytest -q -m integration tests/integration/test_dashboard_js.py` pass. Attach both logs with their counts.
- Rehearse on a scratch home (`BLAST_HOME=<scratchpad dir>`, never `~/.blast`). Register a project, run two `blast bb declare` at once (they get t1 and t2), add an item, attach a file, then run `blast bb show`, `blast bb ref refs/t1/<file>`, and a `blast-server` on a spare port with `--no-agents`. Check that `/api/state` lists both tasks and that `/api/live` fires on a new record. `ls tasks/t1` shows `board.jsonl settings.json refs`.
- The branch is not merged. It waits for Phase 2.

## Phase 2: cutover to generation 2

Before it starts:

- The Phase 1 branch is reviewed and passing, and main has no uncommitted changes.
- No item is running in any project: run `blast bb ls --project <id>` for `blast`, `cc-tasks` and `lynxi-hq`.
- For each open question, the person either answers it on the old board or it is carried over: blast t46 `audit-report-ask-bb` (4 choices), lynxi-hq t2 `planner-replan-2-ask` (steps 1–4 and a choice between A and B).

Each project carries its open tasks and its highest-numbered task, under their own numbers (projects.md §4.11). For blast that is t46 (open), t47 (closed, carried by choice) and t48 (Phase 1 itself, closed, the highest); for lynxi-hq, t2 (open); for cc-tasks, t1 (closed).

| Step | Do | Check |
|---|---|---|
| 2.1 Tag | `git tag board-v1 main` (main before Phase 1 merges) | `git rev-parse board-v1` is main's HEAD |
| 2.2 Checksums | `cd ~/.blast && shasum -a 256 projects/*/blackboard.jsonl > SHA256SUMS` | the file has 3 lines |
| 2.3 Stop the server | `kill $(jq .pid ~/.blast/server.json)` | `http://127.0.0.1:8765` no longer answers |
| 2.4 Archive | `mv ~/.blast ~/.blast-v1` | `cd ~/.blast-v1 && shasum -c SHA256SUMS` says OK 3 times |
| 2.5 Archive reader | `git worktree add .worktrees/board-v1 board-v1` | `BLAST_HOME=~/.blast-v1 uv run --project .worktrees/board-v1 blast bb show t44` prints t44 with its 3 REPORTs |
| 2.6 Merge | Merge the Phase 1 branch into main. | Both suites pass on main. |
| 2.7 New home | `mkdir -p ~/.blast/projects/{blast,cc-tasks,lynxi-hq}`, then copy each `project.json` from `~/.blast-v1/projects/<id>/`. There is no `settings.json` to copy. | `blast project ls` lists the 3 projects with their roots; `blast mem query "board"` returns nothing |
| 2.8 Carry blast t46 (open) | `.worktrees/t46` is clean at `6680fcf`: run `git worktree remove .worktrees/t46` and `git branch -d blast/t46`. Then run `blast bb declare --task t46 "Audit CLI flags command by command"` with t46's target, its 4 `--constraint`s, `--auto --worktree --approve writes --max-cost 20`, and `--summary @file`. The summary covers the plan (t46.2: `bb report` first), where `audit-report` stands, the 4-choice question restated (or the answer), and the archive ids `board-v1 t46.2`, `t46.4`. | `blast bb show t46` |
| 2.9 Carry blast t47 and t48 (closed) | For t47, run `blast bb declare --task t47 "<t47's title>" --target "<t47's target>"`, then `blast bb resolve t47 --summary "<t47.25's resolution>; archive: board-v1 t47.25"`, then `blast bb merged t47 --commit c053ee5`. Do the same for t48, with its archive resolution and the merge commit of step 2.6. | `blast bb show t47` and `blast bb show t48` say RESOLVED, each merged as its commit |
| 2.10 Carry lynxi-hq t2 (open) | Use the procedure of 2.8 in project `lynxi-hq`, with `--task t2` and t2's settings. The summary restates the question of `planner-replan-2-ask` in full (steps 1–4 and the A/B choice), or gives the answer. | `blast bb show t2 --project lynxi-hq` |
| 2.11 Carry cc-tasks t1 (closed) | Use the procedure of 2.9 in project `cc-tasks`, with t1's archive status. | `blast bb show t1 --project cc-tasks` |
| 2.12 Start both servers | The new home: `blast-server` as before (default home `~/.blast`, port 8765). The archive: `BLAST_HOME=~/.blast-v1 uv run --project .worktrees/board-v1 blast-server --port 8788 --no-agents --no-embed`. | 8765 shows blast t46, t47, t48 and lynxi-hq t2; 8788 shows the 3 archived projects. `ls ~/.blast/projects/blast/tasks` prints `t46 t47 t48`, so the next task is t49. |

## Phase 3: delete the generation-1 read paths

This is a worktree task on the new home, run after Phase 2. One rule covers every row: **delete a read path when no write path of the current code produces the shape it reads.** Cite the search for a writer as evidence. When a writer still exists, keep the path and report the writer as `file:line`. Delete the tests and fixtures that build the old shape (`tests/fakes.py` included). Rewrite the doc paragraphs that describe it in place.

| # | Generation-1 shape | Code | Tests | Docs |
|---|---|---|---|---|
| 3.1 | Record kinds that nothing writes: ASK, APPROVE, RESOLVE, PROPOSE, SPIKE_RESULT, CRITIQUE, DECIDER_CHECK, HOLD, RELEASE, COMPACT_SUMMARY, HARNESS_STEP, TASK_SETTINGS, the topic-era records with no `task`, and the turn-based task state they feed | `core/common.py:87-98` (the names); `core/items.py` `ITEM_ACTIONS` (:844) and the branches for these kinds in `item_changes`; the HOLD scan in `held` (:728) and in `Blackboard.run_state` (`core/blackboard.py:1149`); the `TASK_SETTINGS` render (`core/blackboard.py:186`); the APPROVE render (`cli/__init__.py:1151`); turn-based tasks (`cli/__init__.py:452`, the turn and decider fields of `_fold_message`); the CRITIQUE verdict (`harness/handlers.py:84`). Keep the `auto` tag in `run_state`, because `blast set --tag auto` still writes it. | the cases that write these records (`tests/test_board_kinds.py`, `tests/test_blackboard.py`, `tests/test_settings.py`, `tests/test_old_boards.py`) | `board-messages-events.md` |
| 3.2 | Items with no stored state (boards from before item patches) | the replay fallback in `fold` (`core/items.py:870`), `unpatched` (:1117), `unmigrated` (:1178), and the `_derived_*` oracle (:828, `_derived_comment_due` :654) | `tests/test_old_boards.py`; the `_derived_*` comparison in `tests/shadow.py` (keep its check that the stored patches equal the replay of the transition table) | `item-state.md` (:195) |
| 3.3 | A `human` item closed by a plain reply (no `open`), and the `question` kind | `_is_done` (`core/items.py:392`), `pending_reply` (:546), `root_kind` (:591), `harness/scheduler.py:26`; in `thread.js`, `itemThread`'s `legacyAnswer` (:255-302), `briefText` (:545) and `composerModel` (:583); `models.js:146`. `blast bb ask` still writes `human` child items, so only the plain-reply paths go. | the cases that build such replies | `item-state.md` (:114, :154), `item-threads.md` (:37) |
| 3.4 | `work.answer` on a reply turn | `_is_reply_turn` (`core/items.py:927`), `harness/runs.py:18-32`, `thread.js:43` | the cases that write `work.answer` | `item-threads.md` (:64, :183) |
| 3.5 | Cumulative cost on resumes, and finishes without the cost markers | `_normalize_costs` (`core/items.py:879`), `run_costs` (:220), `itemThread` (`thread.js:157`) | the legacy cases in `tests/test_runs.py` | — |
| 3.6 | Runs not tied to an item, a run's result read before the REPLY record existed, and a server older than `run.item` / `run.work` | `harness/scheduler.py:828`, `models.js:20`, `board.js:161`, `isAgentReply` and the code after it (`thread.js:79-85`), `threadCounts` (`thread.js:364`) | the JS cases for these | `work-item-ui-unification.md` |
| 3.7 | A pre-project home (a `blackboard.jsonl` at the home root) | `core/projects.py:256-370` (`legacy_board`, `_legacy_items`, `migrate_legacy`); `blast project migrate`, `_legacy_note` and the hook hint (`cli/__init__.py:2083-2210`); `server.py:378`, `:946`; `dashboard.html:3364` | the migration cases in `tests/test_projects.py` | (`projects.md` is already rewritten) |
| 3.8 | `goal` / `summary` / `refs` inside forms (work-item-forms §4) | `_role_values` and its two calls (`core/items.py:855`, `:997`); the reserved-name filter in `item_schema` (:1393-1404). Keep `check_reserved` and `_check_new_reserved`, because they refuse new writes. | `test_fold_drops_record_fields_from_old_form_values_patches` and the other old-record cases in `tests/test_items.py` and `tests/test_forms.py` | `work-item-forms.md` §4 (the bullet 旧记录只读兼容, and :157, :211) |

Not in this cut: compatibility code that is not about board records.

- CLI legacy flags (`--payload` and the rest in `cli-simplification.md`; t46 audits them)
- the `blast-embed-server` alias in `pyproject.toml`
- the `setup claude` cleanup of legacy hooks
- a bare file path as a ref (`cli/__init__.py:504`)
- the aliases at `core/common.py:378`
- LTM code (`core/memory.py`, `pipeline/engines.py`), because the LTM stays in the archive until it is carried over
- vendored `highlight.min.js`

### Acceptance

- Every row is reported, either as deleted or as kept, with the write path that still produces its shape (`file:line`).
- `grep -rniE "old board|older board|historical board|legacy|from before|unmigrated|_derived_|pre-project" blast` prints only lines that belong to "Not in this cut".
- `uv run pytest -q` and `uv run pytest -q -m integration tests/integration/test_dashboard_js.py` pass. Attach both logs with their counts.
- With the new code, every task of the new home shows (`blast bb show`), and the replay check of `tests/shadow.py` (`check_board`) passes on each task board of the new home.
- The archive is untouched and still reads through its tag: `cd ~/.blast-v1 && shasum -c SHA256SUMS`, then step 2.5's check.
- `git diff --stat` against the base shows the lines removed.
