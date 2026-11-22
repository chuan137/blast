# Plan: cut over to board generation 2

Design: [`projects.md` §4.11](projects.md). There are two phases, in order:

- Phase 1 moves the home. A person runs it, or approves each step, because it moves `~/.blast`. No code changes.
- Phase 2 deletes the generation-1 read paths. It is a worktree task, and it merges only after Phase 1, because its code would misread the archive.

## Phase 1: archive the home, start generation 2

Before it starts:

- t47 (work-item-forms Phase 6, branch `blast/t47`) is merged into main, and main has no uncommitted changes.
- No item is running in any project: run `blast bb ls --project <id>` for `blast`, `cc-tasks` and `lynxi-hq`.
- For each open question, the person either answers it on the old board or it is carried over: blast t46 `audit-report-ask-bb` (4 choices), lynxi-hq t2 `planner-replan-2-ask` (steps 1–4 and a choice between A and B).

| Step | Do | Check |
|---|---|---|
| 1.1 Tag | `git tag board-v1 main` | `git rev-parse board-v1` is main's HEAD |
| 1.2 Checksums | `cd ~/.blast && shasum -a 256 projects/*/blackboard.jsonl > SHA256SUMS` | the file has 3 lines |
| 1.3 Stop the server | `kill $(jq .pid ~/.blast/server.json)` | `http://127.0.0.1:8765` no longer answers |
| 1.4 Archive | `mv ~/.blast ~/.blast-v1` | `cd ~/.blast-v1 && shasum -c SHA256SUMS` says OK 3 times |
| 1.5 Archive reader | `git worktree add .worktrees/board-v1 board-v1` | `BLAST_HOME=~/.blast-v1 uv run --project .worktrees/board-v1 blast bb show t44` prints t44 with its 3 REPORTs |
| 1.6 New home | `mkdir -p ~/.blast/projects/{blast,cc-tasks,lynxi-hq}`, then copy each `project.json` from `~/.blast-v1/projects/<id>/`. There is no `settings.json` to copy. | `blast project ls` lists the 3 projects with their roots; `blast mem query "board"` returns nothing |
| 1.7 Carry blast t46 → t48 | `.worktrees/t46` is clean at `6680fcf`: run `git worktree remove .worktrees/t46` and `git branch -d blast/t46`. Then run `blast bb declare --task t48 "Audit CLI flags command by command"` with t46's target, its 4 `--constraint`s, `--auto --worktree --approve writes --max-cost 20`, and `--summary @file`. The summary covers the plan (t46.2: `bb report` first), where `audit-report` stands, the 4-choice question restated (or the answer), and the archive ids `board-v1 t46.2`, `t46.4`. | `blast bb show t48` |
| 1.8 Carry lynxi-hq t2 → t3 | the same procedure in project `lynxi-hq`, using `--task t3` and t2's settings. The summary restates the question of `planner-replan-2-ask` in full (steps 1–4 and the A/B choice), or gives the answer. | `blast bb show t3 --project lynxi-hq` |
| 1.9 cc-tasks | It has no open task. Its first task in the new home is declared with `--task t2`. | — |
| 1.10 Start the server | start `blast-server` as before (the new `~/.blast` is the default home) | the dashboard shows blast t48 and lynxi-hq t3 |

The archive dashboard, when someone needs it: `BLAST_HOME=~/.blast-v1 uv run --project .worktrees/board-v1 blast-server --port 8788 --no-agents --no-embed`.

## Phase 2: delete the generation-1 read paths

This is a worktree task on the new home, run after Phase 1. One rule covers every row: **delete a read path when no write path of the current code produces the shape it reads.** Cite the search for a writer as evidence. When a writer still exists, keep the path and report the writer as `file:line`. Delete the tests and fixtures that build the old shape (`tests/fakes.py` included). Rewrite the doc paragraphs that describe it in place. Line numbers are as of `fb6a2f8` (t47), so change the code each row names.

| # | Generation-1 shape | Code | Tests | Docs |
|---|---|---|---|---|
| 2.1 | Record kinds that nothing writes: ASK, APPROVE, RESOLVE, PROPOSE, SPIKE_RESULT, CRITIQUE, DECIDER_CHECK, HOLD, RELEASE, COMPACT_SUMMARY, HARNESS_STEP, TASK_SETTINGS, and the turn-based task state they feed | `core/common.py:87-98` (the names); `core/items.py` `ITEM_ACTIONS` (:844) and the branches for these kinds in `item_changes`; the HOLD scan in `held` (:728) and in `Blackboard.run_state` (`core/blackboard.py:1149`); the `TASK_SETTINGS` render (`core/blackboard.py:186`); the APPROVE render (`cli/__init__.py:1151`); turn-based tasks (`cli/__init__.py:452`, the turn and decider fields of `_fold_message`); the CRITIQUE verdict (`harness/handlers.py:84`). Keep the `auto` tag in `run_state`, because `blast set --tag auto` still writes it. | the cases that write these records (`tests/test_board_kinds.py`, `tests/test_blackboard.py`, `tests/test_settings.py`, `tests/test_old_boards.py`) | `board-messages-events.md` |
| 2.2 | Items with no stored state (boards from before item patches) | the replay fallback in `fold` (`core/items.py:870`), `unpatched` (:1117), `unmigrated` (:1178), and the `_derived_*` oracle (:828, `_derived_comment_due` :654) | `tests/test_old_boards.py`; the `_derived_*` comparison in `tests/shadow.py` (keep its check that the stored patches equal the replay of the transition table) | `item-state.md` (:195) |
| 2.3 | A `human` item closed by a plain reply (no `open`), and the `question` kind | `_is_done` (`core/items.py:392`), `pending_reply` (:546), `root_kind` (:591), `harness/scheduler.py:26`; in `thread.js`, `itemThread`'s `legacyAnswer` (:255-302), `briefText` (:545) and `composerModel` (:583); `models.js:146`. `blast bb ask` still writes `human` child items, so only the plain-reply paths go. | the cases that build such replies | `item-state.md` (:114, :154), `item-threads.md` (:37) |
| 2.4 | `work.answer` on a reply turn | `_is_reply_turn` (`core/items.py:927`), `harness/runs.py:18-32`, `thread.js:43` | the cases that write `work.answer` | `item-threads.md` (:64, :183) |
| 2.5 | Cumulative cost on resumes, and finishes without the cost markers | `_normalize_costs` (`core/items.py:879`), `run_costs` (:220), `itemThread` (`thread.js:157`) | the legacy cases in `tests/test_runs.py` | — |
| 2.6 | Runs not tied to an item, a run's result read before the REPLY record existed, and a server older than `run.item` / `run.work` | `harness/scheduler.py:828`, `models.js:20`, `board.js:161`, `isAgentReply` and the code after it (`thread.js:79-85`), `threadCounts` (`thread.js:364`) | the JS cases for these | `work-item-ui-unification.md` |
| 2.7 | A pre-project home (a `blackboard.jsonl` at the home root) | `core/projects.py:256-370` (`legacy_board`, `_legacy_items`, `migrate_legacy`); `blast project migrate`, `_legacy_note` and the hook hint (`cli/__init__.py:2083-2210`); `server.py:378`, `:946`; `dashboard.html:3364` | the migration cases in `tests/test_projects.py` | (`projects.md` is already rewritten) |
| 2.8 | `goal` / `summary` / `refs` inside forms (work-item-forms §4) | `_role_values` and its two calls (`core/items.py:855`, `:997`); the reserved-name filter in `item_schema` (:1393-1404). Keep `check_reserved` and `_check_new_reserved`, because they refuse new writes. | `test_fold_drops_record_fields_from_old_form_values_patches` and the other old-record cases in `tests/test_items.py` and `tests/test_forms.py` | `work-item-forms.md` §4 (the bullet 旧记录只读兼容, and :157, :211) |

Not in this cut: compatibility code that is not about board records.

- CLI legacy flags (`--payload` and the rest in `cli-simplification.md`; t48 audits them)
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
- With the new code, every task of the new home shows (`blast bb show`), and the replay check of `tests/shadow.py` (`check_board`) passes on each board of the new home.
- The archive is untouched and still reads through its tag: `cd ~/.blast-v1 && shasum -c SHA256SUMS`, then step 1.5's check.
- `git diff --stat` against the base shows the lines removed.
