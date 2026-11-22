# Plan: generation 2 — task directories and the cutover

Design: [`projects.md`](projects.md), §4.2 (a directory per task), §4.7 (ids and numbers), §4.8 (refs) and §4.11 (generations). There are three phases, in order:

| Phase | What | Who | Merges |
|---|---|---|---|
| 1 | One directory per task | a worktree task | at the cutover (Phase 2, step 2.6): CLI and server run main, so merging earlier breaks the old home |
| 2 | Cutover: tag, archive, merge, new home, carry tasks, both servers | a person, or Claude with a go-ahead for each step, because it moves `~/.blast` | — |
| 3 | Delete generation-1 read paths & unify generation-2 record schemas (`title` + `goal` + `constraints`, no `payload`, structured `summary`) | a worktree task | with a rebuild of the new home ("Merging Phase 3"): this code misreads both the archive and the records the new home got in Phase 2 |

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
| 2.3 Stop the server | `launchctl bootout gui/$(id -u)/com.blast.server`. A `kill` is not enough: launchd's `KeepAlive` and the `watchfiles` wrapper restart the server, and the merge in 2.6 changes `.py` files. | `http://127.0.0.1:8765` no longer answers, and `launchctl print gui/$(id -u)/com.blast.server` finds no service |
| 2.4 Archive | `mv ~/.blast ~/.blast-v1` | `cd ~/.blast-v1 && shasum -c SHA256SUMS` says OK 3 times |
| 2.5 Archive reader | `git worktree add .worktrees/board-v1 board-v1` | `BLAST_HOME=~/.blast-v1 uv run --project .worktrees/board-v1 blast bb show t44` prints t44 with its 3 REPORTs |
| 2.6 Merge | Merge the Phase 1 branch into main. | Both suites pass on main. |
| 2.7 New home | `mkdir -p ~/.blast/projects/{blast,cc-tasks,lynxi-hq}`, then copy each `project.json` from `~/.blast-v1/projects/<id>/`. There is no `settings.json` to copy. | `blast project ls` lists the 3 projects with their roots; `blast mem query "board"` returns nothing |
| 2.8 Carry blast t46 (open) | `.worktrees/t46` is clean at `6680fcf`: run `git worktree remove .worktrees/t46` and `git branch -d blast/t46`. Then run `blast bb declare --task t46 "Audit CLI flags command by command"` with t46's target, its 4 `--constraint`s, `--auto --worktree --approve writes --max-cost 20`, and `--summary @file`. The summary covers the plan (t46.2: `bb report` first), where `audit-report` stands, the 4-choice question restated (or the answer), and the archive ids `board-v1 t46.2`, `t46.4`. | `blast bb show t46` |
| 2.9 Carry blast t47 and t48 (closed) | For t47, run `blast bb declare --task t47 "<t47's title>" --target "<t47's target>"`, then `blast bb resolve t47 --summary "<t47.25's resolution>; archive: board-v1 t47.25"`, then `blast bb merged t47 --commit c053ee5`. Do the same for t48, with its archive resolution and the merge commit of step 2.6. | `blast bb show t47` and `blast bb show t48` say RESOLVED, each merged as its commit |
| 2.10 Carry lynxi-hq t2 (open) | Use the procedure of 2.8 in project `lynxi-hq`, with `--task t2` and t2's settings. The summary restates the question of `planner-replan-2-ask` in full (steps 1–4 and the A/B choice), or gives the answer. | `blast bb show t2 --project lynxi-hq` |
| 2.11 Carry cc-tasks t1 (closed) | Use the procedure of 2.9 in project `cc-tasks`, with t1's archive status. | `blast bb show t1 --project cc-tasks` |
| 2.12 Start both servers | The new home: `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.blast.server.plist` (default home `~/.blast`, port 8765). The archive: `BLAST_HOME=~/.blast-v1 uv run --project .worktrees/board-v1 blast-server --port 8788 --no-agents --no-embed`. | 8765 shows blast t46, t47, t48 and lynxi-hq t2; 8788 shows the 3 archived projects. `ls ~/.blast/projects/blast/tasks` prints `t46 t47 t48`, so the next task is t49. |

## Phase 3: generation-2 schema unification and generation-1 read-path removal

This is a worktree task, run after Phase 2. Its items run in order: delete the generation-1 read paths (3.1–3.8), then unify the schemas (3.9–3.11), then review. Deleting first leaves less code for the schema change to touch. Two rules cover every row:
- **Rows 3.1–3.8 (delete generation-1 read paths):** delete a read path when no write path of the current code produces the shape it reads. Cite the search for a writer as evidence; when a writer still exists, keep the path and report the writer as `file:line`.
- **Rows 3.9–3.11 (unify generation-2 schemas, [`work-item-forms.md`](work-item-forms.md) §4 & [`board-messages-events.md`](board-messages-events.md)):** switch both writers and readers to the symmetric top-level `title` + `goal` + `constraints` declaration, drop `ITEM.payload` (promote `why`), and make message `summary` structured (`{"title": str, "points": List[str]}`). Because the new home has only carried tasks, carry/re-declare them under the new shape and keep no generation-1 fallbacks.

Delete the tests and fixtures that build old shapes (`tests/fakes.py` included). Rewrite any stale doc paragraphs in place.

| # | Generation-1 shape / Generation-2 change | Code | Tests | Docs |
|---|---|---|---|---|
| 3.1 | Record kinds that nothing writes: ASK, APPROVE, RESOLVE, PROPOSE, SPIKE_RESULT, CRITIQUE, DECIDER_CHECK, HOLD, RELEASE, COMPACT_SUMMARY, HARNESS_STEP, TASK_SETTINGS, the topic-era records with no `task`, and the turn-based task state they feed | `core/common.py:87-98` (the names); `core/items.py` `ITEM_ACTIONS` (:844) and the branches for these kinds in `item_changes`; the HOLD scan in `held` (:728) and in `Blackboard.run_state` (`core/blackboard.py:1149`); the `TASK_SETTINGS` render (`core/blackboard.py:186`); the APPROVE render (`cli/__init__.py:1151`); turn-based tasks (`cli/__init__.py:452`, the turn and decider fields of `_fold_message`); the CRITIQUE verdict (`harness/handlers.py:84`). Keep the `auto` tag in `run_state`, because `blast set --tag auto` still writes it. | the cases that write these records (`tests/test_board_kinds.py`, `tests/test_blackboard.py`, `tests/test_settings.py`, `tests/test_old_boards.py`) | `board-messages-events.md` |
| 3.2 | Items with no stored state (boards from before item patches) | the replay fallback in `fold` (`core/items.py:870`), `unpatched` (:1117), `unmigrated` (:1178), and the `_derived_*` oracle (:828, `_derived_comment_due` :654) | `tests/test_old_boards.py`; the `_derived_*` comparison in `tests/shadow.py` (keep its check that the stored patches equal the replay of the transition table) | `item-state.md` (:195) |
| 3.3 | A `human` item closed by a plain reply (no `open`), and the `question` kind | `_is_done` (`core/items.py:392`), `pending_reply` (:546), `root_kind` (:591), `harness/scheduler.py:26`; in `thread.js`, `itemThread`'s `legacyAnswer` (:255-302), `briefText` (:545) and `composerModel` (:583); `models.js:146`. `blast bb ask` still writes `human` child items, so only the plain-reply paths go. | the cases that build such replies | `item-state.md` (:114, :154), `item-threads.md` (:37) |
| 3.4 | `work.answer` on a reply turn | `_is_reply_turn` (`core/items.py:927`), `harness/runs.py:18-32`, `thread.js:43` | the cases that write `work.answer` | `item-threads.md` (:64, :183) |
| 3.5 | Cumulative cost on resumes, and finishes without the cost markers | `_normalize_costs` (`core/items.py:879`), `run_costs` (:220), `itemThread` (`thread.js:157`) | the legacy cases in `tests/test_runs.py` | — |
| 3.6 | Runs not tied to an item, a run's result read before the REPLY record existed, and a server older than `run.item` / `run.work` | `harness/scheduler.py:828`, `models.js:20`, `board.js:161`, `isAgentReply` and the code after it (`thread.js:79-85`), `threadCounts` (`thread.js:364`) | the JS cases for these | `work-item-ui-unification.md` |
| 3.7 | A pre-project home (a `blackboard.jsonl` at the home root) | `core/projects.py:256-370` (`legacy_board`, `_legacy_items`, `migrate_legacy`); `blast project migrate`, `_legacy_note` and the hook hint (`cli/__init__.py:2083-2210`); `server.py:378`, `:946`; `dashboard.html:3364` | the migration cases in `tests/test_projects.py` | (`projects.md` is already rewritten) |
| 3.8 | `goal` / `summary` / `refs` inside forms (work-item-forms §4) | `_role_values` and its two calls (`core/items.py:855`, `:997`); the reserved-name filter in `item_schema` (:1393-1404). Keep `check_reserved` and `_check_new_reserved`, because they refuse new writes. | `test_fold_drops_record_fields_from_old_form_values_patches` and the other old-record cases in `tests/test_items.py` and `tests/test_forms.py` | `work-item-forms.md` §4 |
| 3.9 | **Symmetric declaration (`title` + `goal` + `constraints`)** on `TASK_CREATED`/`TASK_UPDATED` and `ITEM` | `core/common.py` `TASK_FIELDS` (`target` → `goal`); `core/blackboard.py` `declare_task`, `_fold_event`, `_put_item` (`title`, `goal`, `constraints`; no duplicate `summary` on `ITEM`); `core/engine.py` `get_task_turn_context` (`goal`, `constraints`); `core/items.py` `Item` (`title: str`, `goal: str = ""`, `constraints: Tuple[str, ...] = ()`; remove `goal_title()` first-line splitting); `core/forms.py` `RESERVED_FIELDS = ("title", "goal", "constraints", "summary", "refs")`; `harness/flowspec.py` `item(..., goal="", constraints=())`; `agents/prompting.py` (`task.goal` / `item.goal` / `item.constraints`); `cli/__init__.py` (`declare --goal`, `add --goal --constraint`, `--items` schema with top-level `title`/`goal`/`constraints`, `bb show` text & JSON); `dashboard.py` (`task.goal`, `item.title`/`goal`/`constraints`); `static/dashboard.html` & `static/app/{item-view,story,lib/thread,lib/models}.js` (render `title` + `goal` + `constraints` identically for task and item; delete `rawFirstLine` splitting). | update `tests/test_blackboard.py`, `tests/test_items.py`, `tests/test_forms.py`, `tests/test_cli.py`, `tests/test_prompts.py`, `tests/test_dashboard.py`, `tests/integration/js/` | `blast/prompts/{planner/step,reviewer/step,worker_common}.md`, `blast/skills/blast/SKILL.md`, `.claude/skills/blast/SKILL.md` |
| 3.10 | **Remove `ITEM.payload` (promote `why`)** | `core/items.py`: drop `payload` from `Item`, add `why: Optional[Dict[str, Any]] = None` (emitted in `to_fields()` only when set); `harness/handlers.py`: pass `why={...}` directly instead of `payload={"why": ...}`; `harness/flowspec.py`: remove `payload=`; `agents/prompting.py`: read `work["why"]` directly and delete `payload_lines`; `cli/__init__.py`: remove `"payload"` from `ITEM_FIELDS`, delete `--payload` on `bb add`, read `item.why` in `_show_item`, refuse `"payload"` in `--items`; `dashboard.py`: emit `why` (when set) instead of `payload`; `static/app/{story,item-view,lib/thread,right-timeline}.js`: delete `Spec` (`Target` / `Success criteria`) and all `item.payload` parsing. (Keep `core/memory.py` and `pipeline/stages.py` LTM `payload`.) | update `tests/test_items.py`, `tests/test_handlers.py`, `tests/test_cli.py`, `tests/test_prompts.py`, `tests/integration/js/` | `blast/skills/blast/SKILL.md`, `.claude/skills/blast/SKILL.md`, `docs/design/cli-simplification.md` |
| 3.11 | **Structured `summary: {"title": str, "points": List[str]}`** on message records (`REPORT`, `RESOLVE_TASK`, `BLOCKED`, `REPLY`, `DROP`, `CHECKPOINT`, `YIELD`) | `core/common.py` & `core/blackboard.py`: validate `summary` as `{"title": non-empty 1-line str (≤160 chars), "points": list[str] (default [], total ≤1500 chars)}`; `cli/__init__.py`: `--summary TITLE` + repeatable `--point TEXT` on `report`, `resolve`, `reply`, `drop`, `checkpoint` (multi-line / `@file` `--summary` splits line 1 → `title`, remaining non-empty lines → `points`); `agents/prompting.py` & `core/items.py`: `returns` / `after` carry `{summary: {title, points}, refs, form}` and render `title` + bulleted `points`; `dashboard.py` & `server.py`: pass structured `summary` through `/api/state` and accept `{title, points}` (or split multi-line note) from `HumanCard` / Composer; `static/app/{story,item-view,question-card,lib/models,lib/thread,lib/text}.js`: compact views (`StoryBlock` `↳`, `bb show` default) show `summary.title`; expanded views (`ItemFullCard`, `Result`, `bb show --full`) render `summary.title` + `<ul>` of `summary.points` (`N = 0` renders title only); delete `expandClauses()` prose-splitting band-aid in `lib/text.js`. | update `tests/test_blackboard.py`, `tests/test_items.py`, `tests/test_cli.py`, `tests/test_prompts.py`, `tests/test_dashboard.py`, `tests/integration/js/` | `blast/prompts/{planner/step,reviewer/step,worker_common}.md`, `blast/skills/blast/SKILL.md`, `.claude/skills/blast/SKILL.md` |

Not in this cut: compatibility code that is not about board records.

- remaining CLI legacy flags in `cli-simplification.md` (`--payload` is deleted in 3.10; t46 audits the rest)
- the `blast-embed-server` alias in `pyproject.toml`
- the `setup claude` cleanup of legacy hooks
- a bare file path as a ref (`cli/__init__.py:504`)
- the aliases at `core/common.py:378`
- LTM code (`core/memory.py`, `pipeline/engines.py`, `pipeline/stages.py`), because the LTM stays in the archive until it is carried over
- vendored `highlight.min.js`

### Acceptance

- Every row is reported, either as deleted or as kept, with the write path that still produces its shape (`file:line`).
- `grep -rniE "old board|older board|historical board|legacy|from before|unmigrated|_derived_|pre-project" blast` prints only lines that belong to "Not in this cut".
- `grep -rn "payload" blast/core/items.py blast/harness/ blast/agents/prompting.py blast/static/app/` prints nothing (except unrelated HTTP/diff comments), and `blast bb show <task> --json` shows symmetric top-level `title`, `goal`, `constraints` on both the task and every item, top-level `why` only on director items, and `summary: {"title": ..., "points": [...]}` on message records.
- `uv run pytest -q` and `uv run pytest -q -m integration tests/integration/test_dashboard_js.py` pass. Attach both logs with their counts.
- Rehearse on a scratch home (`BLAST_HOME=<scratchpad dir>`, never `~/.blast`): `bb declare` and `bb add` with `--goal` and `--constraint`, `bb report` with `--summary` and `--point`, `bb ask`, then `bb show --json` and `/api/state` on a spare-port `blast-server --no-agents`. The replay check of `tests/shadow.py` (`check_board`) passes on each of its task boards.
- The archive is untouched and still reads through its tag: `cd ~/.blast-v1 && shasum -c SHA256SUMS`, then step 2.5's check.
- `git diff --stat` against the base shows the lines removed.

### Merging Phase 3: rebuild the new home

The records the new home got in Phase 2 are in the shapes Phase 3 deletes, so the merge rebuilds the new home under the new code. The archive and its server on 8788 are not touched.

| Step | Do | Check |
|---|---|---|
| 3.12 Stop the server | as in 2.3 | 8765 no longer answers |
| 3.13 Set the provisional home aside | `mv ~/.blast ~/.blast-v2-draft` | `~/.blast` is gone |
| 3.14 Merge | Merge the Phase 3 branch into main. | Both suites pass on main. |
| 3.15 New home | as in 2.7 | as in 2.7 |
| 3.16 Convert the carried tasks | Run the one-off conversion script (projects.md §4.11; it lives in the session scratchpad, never in `blast/`). From `~/.blast-v1`: blast t46, t47 and t48, lynxi-hq t2, cc-tasks t1. From `~/.blast-v2-draft`: blast t49, because Phase 3 ran there. Each task keeps every message and event (ids, timestamps, authors), its `settings.json` and its refs files. The script maps the old fields, refuses a record it cannot map, and regenerates the `ITEM_UPDATED` patches with the new code's replay. Then record the merges that happened after the archive: `blast bb merged t48 --commit 0562aac`, and t49 with the merge of 3.14. The draft's re-asked questions on t46 and lynxi-hq t2 are not carried: the original questions are carried, still open. | For every carried task: `check_board` passes on its board; `blast bb show <task> --json` lists the same items, states and message ids as the archive's `bb show` (or the draft's for t49), with top-level `title`, `goal`, `constraints` and `summary: {title, points}`; `blast bb ref t46.3` resolves |
| 3.17 Start the server | as in 2.12 (the new home only) | 8765 shows blast t46–t49 and lynxi-hq t2; `ls ~/.blast/projects/blast/tasks` prints `t46 t47 t48 t49`, so the next task is t50 |

`~/.blast-v2-draft` then holds nothing the archive and the rebuilt home lack, except the two re-asked questions. It is kept until the person drops it.
