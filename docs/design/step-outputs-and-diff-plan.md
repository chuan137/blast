# Step Outputs and Diff: Implementation Plan

**[PARTIAL]**（树对和共用视图已实现，行内差异高亮属于后续工作。）

代码依据：[blast/agents/gitsnap.py](../../blast/agents/gitsnap.py) · [blast/static/app/changes.js](../../blast/static/app/changes.js)。

Spec: [step-outputs-and-diff.md](step-outputs-and-diff.md). Three phases; each ends green (`pytest`, JS integration tests) and leaves no old path beside the new one. Line numbers below are from the audit and may drift; search by name.

## Phase 1: Tree-pair capture, step.git shape, task total

**[DONE]**

**Edit**
- `blast/agents/gitsnap.py`: replace `head` / `snapshot(cwd, base)` with `tree(cwd)` (throwaway `GIT_INDEX_FILE`, `add -A`, `write-tree`) and `snapshot(cwd, base_tree)` → `diff base_tree tree`, numstat, stat. Return `{base_tree, tree, diff_ref?, files[{path,status,added,deleted}], stat}`. Add a helper to pin `refs/blast/<task>/<item>/{pre,post}` via `update-ref`.
- `blast/agents/runner.py`: at launch (~line 274) call `gitsnap.tree(cwd)` instead of `gitsnap.head`; in `_record_git` (~500-516) write the one new shape, keep writing `refs/<task>/<key>.diff`, compute `shared` by comparing the run interval with other running/finished items on the same cwd.
- `blast/harness/gitstate.py`: add `task_total(roots, task)` with priority merge commit → active worktree (`gitsnap.tree`) → unmerged branch → none, returning the same file shape through `parse_diff`. Make `task_diff` call it as its only path; `/api/diff?task=T` returns `200 {source:'none', files:[], items}` instead of 404 when no source exists.

**Delete**
- `gitsnap.py`: `commits` loop, `head` / `base` commit fields, `diff base` against HEAD.
- `runner.py`: the HEAD base read; the flat writer in `_record_git`.
- `gitstate.task_diff`: the three-way source branching.
- Old records with the old shape stay readable: readers tolerate missing `base_tree` / `shared`; no migration.

**Acceptance / verification**
- `tests/test_gitsnap.py` (new, tmp git repo): two sequential steps in one worktree with uncommitted edits → step 2's diff holds only step 2's changes; untracked file included; `.gitignore`d file excluded; clean tree → empty files, no `diff_ref`; non-repo → `None`; real index, HEAD and branch unchanged; pinned refs exist.
- `shared=true` test with overlapping intervals; false when sequential.
- `tests/test_dashboard.py` / gitstate tests: `task_total` before merge, after merge, and with a commit made outside any step; same file shape as a step.
- `pytest -q` green.

## Phase 2: One Diff component, openDiff everywhere, UI deletions

**[DONE]**

**Edit**
- `blast/static/app/changes.js`: rebuild around one `Diff` component: parsed hunks, two gutters, all files in one scroll, sticky headers with `+A −D` and collapse (large/binary collapsed), `shared` note, wrap toggle. Reuse the existing `blast/static/vendor/highlight.min.js` (`window.hljs`; do not re-vendor), lazy per expanded file by extension. Add the tabular gutter (old / new line numbers + sign), hunk context headers, muted `dir/` + bold filename, status badges, a file-jump popover (opened from the n/N counter) over the immediately-rendered scroll, and Wrap / Collapse-all in a `⋯` menu with Wide as a Tier 1 panel icon (toolbar per [inspector-toolbar.md](inspector-toolbar.md)). Add `--diff-add` / `--diff-del` (and gutter/badge) CSS vars for light and dark.
- `blast/static/dashboard.html` + `app/index.js`: single `openDiff(source, path?)` (opens `#right-inspector` if closed → Changes tab, auto-widens to ≥640px / 52vw when narrower, sets source and focus, URL-synced; file name = scroll anchor). `hasChanges(task)` = `task.worktree || task.merge ||` any item has `diff_ref`. Mount `Diff` only in the Changes tab.
- `story.js` (`.sb-diff`), `item-view.js` (thread), right Timeline: call `openDiff`; no inline diff.
- `scripts/tailwind/input.css` and rebuilt `blast/static/tailwind.css`: one diff CSS block.

**Delete**
- `story.js`: inline Diff/Changes, `m.changes` mount, `fetchDiff`.
- `models.js`: `changesModel`.
- `item-view.js`: local Changes / `th-changes` raw-ref open.
- `dashboard.html`: `openDiffFile`, `diffKey` / `diffOfKey`, the `diff:` file-tab branch.
- `index.js`: `renderDiffFile` export; its use in `tests/integration/js/components.mjs` (~line 398) is replaced by a `Diff` test.
- CSS: `.ch-diff`, `.d-*`, `.th-changes`, duplicate `.ch-file` / `.ch-add` / `.ch-del` (old lines ~433-441, 1019-1035, 1077).

**Acceptance / verification**
- JS tests (`tests/integration/test_dashboard_js.py`, `js/story_block.mjs`, `js/item_card.mjs`): clicking a step's Diff from Timeline, Thread and Right Timeline opens the Changes tab with all files rendered, no per-file click; file name focuses that file; collapse works; the `shared` note shows when set; the step with no diff has no Diff control.
- Manual (dashboard, light and dark): multi-file diff scrolls with sticky headers, gutters aligned, highlighting present, long lines scroll or wrap, binary/large collapsed. URL reload restores the view.
- `grep -rn "ch-diff\|th-changes\|renderDiffFile\|openDiffFile\|diffOfKey\|changesModel\|fetchDiff" blast tests scripts` → no hits.
- `pytest -q` green.

## Phase 3: Result card, agent formatter, --handoff removal (then optional polish)

**[PARTIAL]**（结果卡和共用格式化器已落地，行内高亮仍待做。）

**Edit**
- `blast/dashboard.py`: no per-task git on `/api/state`. Result's stat and changed files come from `/api/diff?task=T` (`gitstate.task_total`) for the viewed task, plus board artifacts and verdicts.
- `blast/static/app/story.js` (Result `.sb-result`; one card for planner `--close` REPORT / `it.final` and for `RESOLVE_TASK`, human or auto-resolved): order summary → Changes row + "Review all changes" (`openDiff(task)`) → Deliverables (changed files, then `taskArtifacts`) → chips → handoff last; N_diff=0 hides the Changes row and moves handoff docs and decision fields into Deliverables.
- `blast/agents/prompting.py`: one formatter used by `after_lines` and the reply-token helper; `blast bb show` uses it and adds the task total line. Output: `summary`, `diff: refs/<task>/<key>.diff (N files, +a/-b)` when any, form fields, `handoff:` only if present.
- `blast/prompts/worker_common.md` (report = commit), `reviewer/step.md` (open diff ref first), `planner/step.md` (route on summaries + stats), other `step.md` files for any handoff-first wording.
- `blast/core/forms.py`: summary advice in commit style; keep the 1500 cap.
- CLI (`blast/cli` report command): remove `--handoff`, its usage, hint, guard lists and fold code; `--attach` stays.

**Delete**
- Handoff-first wording in prompts; the `--handoff` code listed above. Old records with handoff refs keep rendering.

**Acceptance / verification**
- `tests/test_prompting.py` / `tests/test_forms.py` / `tests/test_cli.py`: formatter output with and without diff and handoff; no `diff:` line when `files` is empty; `report --handoff` is rejected; `--attach` works; summary advice text updated.
- Dashboard tests: `/api/diff` for a non-worktree task returns 200 `source:'none'`; `/api/state` spawns no git subprocess; a RESOLVE_TASK-resolved task renders the same Result card as a `--close` one; `openDiff` opens a closed inspector, widens to ≥640px, shows the file-jump popover and the `⋯` toggles. Result with diff shows the Changes row and button; docs-only task shows no Changes row, no `+0`, and its docs under Deliverables; Result's changed-file list matches the Changes tab at task scope.
- `grep -rn -- "--handoff" blast docs` only in historical context.
- `pytest -q` green.

**[TODO] Optional polish** (separate follow-up, not blocking): intra-line highlights, further hljs tuning.

## Existing docs to update

**[DONE]**

- `work-item-ui-unification.md`: the Diff entry (row 3), the `FileLinks` + Changes line in the done-state table and the `ItemFullCard` row now describe one `openDiff` route into the Changes tab, with Result showing a Changes row at task scope. Updated in place.
- `cli-simplification.md`: the `report` row no longer lists `--handoff`; `--attach` is the only attachment path. Updated in place.
- `work-item-forms.md` / `work-item-forms-plan.md`: no direct contradiction; no change.
