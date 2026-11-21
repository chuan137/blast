# Step Outputs and Diff: Implementation Plan

Spec: [step-outputs-and-diff.md](step-outputs-and-diff.md). Three phases; each ends green (`pytest`, JS integration tests) and leaves no old path beside the new one. Line numbers below are from the audit and may drift; search by name.

## Phase 1: Tree-pair capture, step.git shape, task total

**Edit**
- `blast/agents/gitsnap.py`: replace `head` / `snapshot(cwd, base)` with `tree(cwd)` (throwaway `GIT_INDEX_FILE`, `add -A`, `write-tree`) and `snapshot(cwd, base_tree)` → `diff base_tree tree`, numstat, stat. Return `{base_tree, tree, diff_ref?, files[{path,status,added,deleted}], stat}`. Add a helper to pin `refs/blast/<task>/<item>/{pre,post}` via `update-ref`.
- `blast/agents/runner.py`: at launch (~line 274) call `gitsnap.tree(cwd)` instead of `gitsnap.head`; in `_record_git` (~500-516) write the one new shape, keep writing `refs/<task>/<key>.diff`, compute `shared` by comparing the run interval with other running/finished items on the same cwd.
- `blast/harness/gitstate.py`: add `task_total(roots, task)` (merge-base of base branch → worktree tree; merged → base → merge commit) returning the same file shape through `parse_diff`. Make `task_diff` call it as its only path.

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

**Edit**
- `blast/static/app/changes.js`: rebuild around one `Diff` component: parsed hunks, two gutters, all files in one scroll, sticky headers with `+A −D` and collapse (large/binary collapsed), `shared` note, wrap toggle. Vendor highlight.js under `blast/static/` (lazy per expanded file, by extension) and add `--diff-add` / `--diff-del` CSS vars for light and dark.
- `blast/static/dashboard.html` + `app/index.js`: single `openDiff(source, path?)` (inspector → Changes tab, sets source and focus, URL-synced; file name = scroll anchor). Mount `Diff` only in the Changes tab.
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

**Edit**
- `blast/dashboard.py`: lazy, cached `result` block from `gitstate.task_total` + `taskArtifacts` (changes row data, changed files, branch, merge state).
- `blast/static/app/story.js` (Result `.sb-result`): order summary → Changes row + "Review all changes" (`openDiff(task)`) → Deliverables (changed files, then `taskArtifacts`) → chips → handoff last; N_diff=0 hides the Changes row and moves handoff docs and decision fields into Deliverables.
- `blast/agents/prompting.py`: one formatter used by `after_lines` and the reply-token helper; `blast bb show` uses it and adds the task total line. Output: `summary`, `diff: refs/<task>/<key>.diff (N files, +a/-b)` when any, form fields, `handoff:` only if present.
- `blast/prompts/worker_common.md` (report = commit), `reviewer/step.md` (open diff ref first), `planner/step.md` (route on summaries + stats), other `step.md` files for any handoff-first wording.
- `blast/core/forms.py`: summary advice in commit style; keep the 1500 cap.
- CLI (`blast/cli` report command): remove `--handoff`, its usage, hint, guard lists and fold code; `--attach` stays.

**Delete**
- Handoff-first wording in prompts; the `--handoff` code listed above. Old records with handoff refs keep rendering.

**Acceptance / verification**
- `tests/test_prompting.py` / `tests/test_forms.py` / `tests/test_cli.py`: formatter output with and without diff and handoff; no `diff:` line when `files` is empty; `report --handoff` is rejected; `--attach` works; summary advice text updated.
- Dashboard tests: Result with diff shows the Changes row and button; docs-only task shows no Changes row, no `+0`, and its docs under Deliverables; Result's changed-file list matches the Changes tab at task scope.
- `grep -rn -- "--handoff" blast docs` only in historical context.
- `pytest -q` green.

**Optional polish** (separate follow-up, not blocking): intra-line highlights, further hljs tuning.

## Existing docs to update

- `work-item-ui-unification.md`: line 51 ("Diff button … jumps to `#<task>/<item>`") and 144 / 192 (`FileLinks` + `▸ Changes · N files +A −D`, `ItemFullCard` Changes) describe a local Changes expansion. Update them to "one `openDiff` route into the Changes tab; Result shows a Changes row at task scope"; the wireframe near lines 105-107 keeps the `▸ Changes` label as a button.
- `cli-simplification.md`: line 51 lists `[--handoff H]` on `report`; remove it and note `--attach` as the only attachment path.
- `work-item-forms.md` / `work-item-forms-plan.md`: no direct contradiction; no change.
