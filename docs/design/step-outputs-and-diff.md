# Step Outputs and Diff

**[PARTIAL]**（累计 diff 已实现，分栏、行内高亮、逐项 worktree 与虚拟列表仍为规划。）

代码依据：[blast/agents/gitsnap.py](../../blast/agents/gitsnap.py) · [blast/harness/gitstate.py](../../blast/harness/gitstate.py) · [blast/static/app/changes.js](../../blast/static/app/changes.js)。

Tree-pair capture and the shared Changes view are implemented. The [implementation plan](step-outputs-and-diff-plan.md) records the phases.

Rules applied: 1 entity = 1 mental model in every view, N=0 is clean, deletions are explicit, no patch seams.

## Problem

A step's useful output is *why it did it* and *what it changed*. The original design addressed these problems.

1. **Per-step diffs are wrong.** `gitsnap` diffs against the `HEAD` read at launch. Implementers leave work uncommitted, so every later step in the same worktree shows the cumulative diff, not its own. Untracked files are missed.
2. **The same diff renders three ways** (`story.js` `.ch-diff`, `changes.js` `DiffFile`, `dashboard.html` `openDiffFile`) with colliding CSS (`.d-*`, `.ch-*`).
3. **Reading a diff costs N+1 clicks**: open the list, then click each file.
4. **Result does not show the deliverable.** It shows the summary and a handoff link; the task's total change is not visible.
5. **Agents never see the diff.** `diff_ref` is written but not surfaced to downstream prompts or `blast bb show`. The handoff (`--attach`) is treated as primary evidence.

## Core Model: a step is a commit

**[DONE]**

一个 Item 可以经历多次 REPORT。每次回报的 `summary` 解释这次完成了什么，`notes` 补充取舍、限制和待核实事项。Harness 将符合条件的代码版本写入 Git，并把 SHA 放入 REPORT 的 `refs`。Implementer 无需手填 commit、PR 或实现理由字段。

同一份工作有三个查看范围。

| 想回答的问题 | 查看位置 |
|---|---|
| 这次回报交付了什么版本？ | REPORT 的 commit SHA。与父提交比较可见本次提交的改动。 |
| 这个 Item 到目前为止改了什么？ | `refs/<task>/<key>.diff`，按下文多回合规则累计。 |
| 整个 Task 最终带来了哪些变化？ | `gitstate.task_total`。内置合并会记录合并前的目标分支 HEAD，快进合并多个提交时也能看到完整变化。 |

## Rules and Mechanics

### Local commits at REPORT

**[DONE]** · [回报校验](../../blast/core/blackboard.py) · [提交逻辑](../../blast/core/report_commit.py) · [回归测试](../../tests/test_report_commit.py)

#### 为什么由 Harness 在审查前提交

REPORT 是执行者把一个可检查版本交给后续角色的时点。此时 Harness 同时掌握运行基线、工作目录、Item、回报编号和通过校验的文件树，可以将它们关联起来。由 Harness 统一提交，执行者无需自行选择分支、暂存范围和提交时机。

**接受 REPORT 只说明回报通过了流程校验。** Reviewer 仍需依据验收条件、累计 diff 和测试证据判断实现质量。保留未通过审查的版本，才能复现当时的问题、比较修复前后的行为，也能在后续修复引入回归时找回旧实现。合并到目标分支需要独立决策，REPORT 不触发 merge 或 push。

例如，同一任务启用了独立 Tester 和 Reviewer。

| 事件 | 任务分支 | 审计记录 |
|---|---|---|
| Tester 回报失败测试 | A | 测试版本及其证据 |
| Implementer 首次回报 | A → B | 首版实现 B |
| Reviewer 给出 fail | A → B | 审查意见保留在看板上 |
| Implementer 回报修复 | A → B → C | 新增 C，保留 B |
| Reviewer 给出 pass | A → B → C | 按现有流程完成该项，目标分支仍未改变 |

比较 B 和 C 能看出修复了什么。若要判断最终实现是否覆盖全部验收条件，还要检查 Item 的累计改动。若 Reviewer 给出 redesign，则交回 Planner 重新规划，已有版本仍可追溯。

#### 哪些回报会提交

- 任务启用了独立 worktree，且能匹配到唯一活跃的写入角色运行。目录必须是项目注册的 `.worktrees/<task>`，当前分支必须是 `blast/<task>`。
- 共享 checkout、只读角色、没有活跃运行的手工回报均沿用原流程。文件树与 HEAD 相同时也不创建空提交。进程失败或中断且没有成功回报时，仅保留可用的运行快照。
- Runner 记录启动时的 HEAD 和文件树。若 HEAD 移动、索引含有独立暂存内容或起始改动归属不明，Harness 拒绝自动提交并保留现场。同一 Item 中断后可以续写，前提是连续运行的目录、角色、HEAD 和快照都能对应，且快照未标记为共享。
- 任务工作树按单个写入者调度。快照包含 Git 未忽略的新文件。运行期间，若有人同时直接编辑这个目录，Git 无法可靠区分文件作者，因此应在其他 checkout 操作。

#### 如何固定审查版本

1. Harness 在看板锁内校验回报。冻结文件检查和提交使用同一份文件树。若回报引用标准的 `tests: refs/…tests.json` 产物，其 `tree` 必须与提交树一致。纯文本测试说明无法提供这种校验。
2. Harness 用 `git commit-tree` 提交已校验的树，父提交为原 HEAD。提交消息来自 `summary`，并附带 `Blast-Task`、`Blast-Item` 和 `Blast-Report`。这条路径不执行常规 `git commit` 钩子。
3. Git 在同一次引用事务中检查旧分支位置、推进任务分支并创建 `refs/blast/<task>/reports/<report-id>`。该引用在任务分支清理后仍保留提交。Harness 同步索引，并将 `type=commit`、`relation=report` 和完整 SHA 写入看板 REPORT 的 `refs`。
4. [Runner](../../blast/agents/runner.py) 结束时使用已回报的树计算 diff。回报之后的编辑不会混进本次审查版本。每轮有改动时可另存 `<key>.turn-<n>.diff`，供比较单轮与累计改动。

#### 审计与恢复

从看板取出要核对的 SHA。以下命令使用示例任务和回报编号，执行前替换为实际值。在独立目录打开旧版本可以保留当前修复现场。

```bash
revision=refs/blast/t1/reports/t1.2
git rev-parse "$revision"
git show "$revision"
git worktree add --detach ../inspect-t1-2 "$revision"
```

Git 引用事务和看板追加分属两个存储系统。看板追加抛出异常时，Harness 尝试回退分支、审计引用和索引，保留工作文件。进程被强制终止或回退期间分支再次移动，都可能需要人工核对。此时先暂停该任务的写入，用 `git status`、`git log -1 --format=%B` 和 `git for-each-ref refs/blast/t1/reports/` 核对任务分支、提交尾注、审计引用与看板记录。先保留现场，再处理缺失或冲突的记录。仅凭分支已前进无法判定 REPORT 已写入或审查已通过。

### Per-step diff capture (backend)

**[DONE]**

- **Trees, not commits.** At item launch and at finish the harness computes a tree with `git write-tree` on a throwaway `GIT_INDEX_FILE` after `git add -A` (honours `.gitignore`, includes untracked files). Snapshot capture leaves the index and branch untouched. For a committed REPORT the final tree comes from the pinned revision.
- **Diff = pre tree → post tree** (`git diff <pre> <post>`). Both trees are pinned as `refs/blast/<task>/<item>/pre` and `.../post` so they survive gc.
- **Recorded shape**, replacing the old `git` dict wholesale:
  `step.git = {base_tree, tree, diff_ref, files:[{path,status,added,deleted}], stat, shared}`.
  `diff_ref` is the existing `refs/<task>/<key>.diff` file.
- **`shared`**: true when this step's run interval overlaps another step's in the same worktree. Attribution is then approximate; the UI shows an amber dot on the `⋯` menu and, as its first line, "shared worktree: changes may include parallel steps". Exact isolation would need a worktree per parallel item (scheduler change, out of scope).
- **Task total** is one derived function `gitstate.task_total` with a fixed source priority: (1) the merge commit (base → merge commit); (2) the active worktree (merge-base of the base branch → current worktree tree, via `gitsnap.tree`); (3) the unmerged branch (merge-base → branch tip); (4) none. It returns the same file shape through the same `parse_diff`. Never stored per step. (Chosen over "first step's base_tree → latest tree" because it also covers commits made outside steps.)
- **No git / non-repo cwd**: `step.git` is absent. No placeholders.

### Multi-turn items: one cumulative diff per item

**[DONE]**

An item is one deliverable, so its `git` is cumulative over all its non-comment turns (reply turns,
the resume after a yield, restarts), not the latest turn's delta. At launch the runner reads the
item's git so far (`prev_git`, from `core.runs.item_gits`) beside `turn_base = tree(cwd)`; at finish
`runner._record_git` writes `AGENT_FINISHED.data.git` and `refs/<task>/<key>.diff` by case:

| Case | Test | `git` and `refs/<task>/<key>.diff` |
|---|---|---|
| First turn | no `prev_git` | `turn_base` → now, as above; pins `pre` / `post` |
| Contiguous turn | `prev_git.tree == turn_base` (nothing else touched cwd in between) | one snapshot `prev_git.base_tree` (`T_0`) → now: net reverts cancel, a turn that edits nothing keeps the whole earlier diff; pins `pre = T_0`, `post = T_n` |
| Disjoint turn | `prev_git.tree != turn_base` (another item, such as a yielded child, edited cwd in between), or `prev_git.merged` | the turn's own changes only. 0 files: `prev_git` carried forward unchanged. Otherwise the turn diff is kept at `refs/<task>/<key>.turn-<n>.diff` (`turn_diff_ref`, pinned at `.../turn-<n>/pre`, `post`) and `gitsnap.merge_snapshots` merges it onto `prev_git` (stats summed by `path`, patches concatenated in turn order); `merged: true` |

- Every new record carries `turn_files`, the files the latest turn alone changed.
- A child's or sibling's edits are never attributed to the parent: a parent that edited nothing
  across a yield has no diff, however much its children changed.
- Once merged, an item stays merged: its next turns merge too, since `T_0 → now` would take in the
  intervening edits.
- **One reader.** `core.runs.item_gits(entries)` returns each item's latest finished run's `git`; it
  feeds `prompting.step_gits` (prompts and `blast bb show`), the CLI and `dashboard.items_view`
  (`/api/state`), so every view shows the same diff. On a board from before cumulative diffs (no
  `turn_files`), a later run that changed nothing does not replace an earlier run's diff.

### One Diff component (UI)

**[DONE]**

- Lives in `changes.js`; mounted **only** in the right Changes tab. There is no second renderer.
- **Rendering**: parsed hunks with hunk context headers (`@@ … @@` plus the function/context text); a tabular gutter of old line number, new line number and a sign column (`+` / `−` / space) in fixed-width cells so code columns align; per-file syntax highlighting by extension, lazily for expanded files, using the already-vendored `blast/static/vendor/highlight.min.js` (`window.hljs`): no second copy is vendored. Unified view only. Intra-line highlights are an optional later polish.
- **File headers**: sticky, showing the directory in muted text and the file name in bold, a status badge (added / modified / deleted / renamed / binary), `+A −D`, and a collapse toggle. Big or binary files start collapsed.
- **Theme**: CSS vars `--diff-add` / `--diff-del` (and gutter, hunk-header and badge vars), defined for light and dark.
- **Multi-file view**: all files are rendered immediately in one scroll (no per-file click). The files are listed in the **file-jump popover** (opened from the n/N counter; `.menu-item` rows, `.check` on the **active file**); picking one always scrolls to that file, also the active one after the reader scrolled away. There is no permanent jump strip.
- **Toolbar**: one quiet 40px row, `#inspector-sub`, under the shared tab bar; see [inspector-toolbar.md](inspector-toolbar.md). **Wrap** (on by default) and **Collapse / Expand all** live in its `⋯` menu; **Wide** is a panel icon in the tab bar (`#inspector-bar`).
- **Wrap by default, zero horizontal scroll.** A diff reads top-down: `wrap = expand.get('diff-wrap') !== false`, so Wrap is pressed until the reader turns it off (then each file scrolls sideways, as before). In wrap mode no element of a file may be wider than the panel (`scrollWidth <= clientWidth` on every `.dv-scroll`, `.dv-lines`, `.dv-hunk`, `.dv-row`), even with long `@@` context or long markdown lines. The CSS that holds this:
  - `.dv.is-wrap .dv-lines { width: 100%; grid-template-columns: minmax(0, 1fr) }`: the line grid's one track can shrink. A bare grid has an `auto` track, which grew to the widest no-wrap hunk header (697px lines in a 384px pane).
  - `.dv-hunk { min-width: 0; overflow: hidden }`; in wrap mode `white-space: normal; flex-wrap: wrap` and the range/context wrap anywhere.
  - `.dv.is-wrap .dv-scroll { overflow-x: hidden }`, `.dv-row { min-width: 0 }`, `.dv-code { white-space: pre-wrap; overflow-wrap: anywhere; word-break: break-word; min-width: 0 }`, and static (not sticky) line-number gutters.
- **Step navigation** (`#inspector-sub`, keys `,` `.`): the source picker lists the task total, then every step with a diff. Its steps come from the loaded diff (`run.items`, else `total.items`), else from the board's own item `git` records (`diffItems` in `dashboard.html`), so the picker and arrows work before `/api/diff` answers and on tasks without a worktree. Beside it, **‹ / ›** cycle through `['' (task total), ...steps]`, each titled with its target ("Next diff: Implement"). On a step, an **All changes** ghost button (an icon below 480px) goes back to the task total in one click. Any source switch starts at the top of the scroll, on file 1.
- **File navigation** (`#inspector-sub`, when there are 2+ files, keys `j` `k`): **↑ n / N ↓**. The counter names the active file, which follows `jump()` and the reader's scrolling (the last file whose header reached the top); clicking it opens the file-jump popover. Each sticky file header carries quiet **↑ ↓** arrows to the neighbour file; they stop the click, so they never fold the file.
- **One route:** `openDiff(source, path?)` sets `source` (step item or task) and optional focus file, syncs to the URL, and makes the diff readable on arrival: it opens `#right-inspector` if closed and switches to the Changes tab. **Entering the Changes tab by any route** (`openDiff`, the tab row, a `?tab=changes` URL) auto-widens the inspector to a comfortable diff width when it is narrower (at least 640px, or 52vw if larger); leaving it for Timeline/Files gives an auto-widened inspector its earlier width back. A width the reader chose (the resizer, or Wide) is never overridden. Wide toggles between wide and the standard width. Every entry point calls `openDiff`: Timeline `.sb-diff`, Item Thread, Right Timeline, Result. File names are anchors into the same view (scroll to file), never a different view. N files = 1 click.
- The centre file tabs no longer show diffs. The diff is the main object and has its own tab.

### Result card

**[DONE]**

Three parts, top to bottom:

1. **Header**: `RESULT` label, inline semantic chips right beside it (`review: pass|fail`, `merged <sha>` or `unmerged` for an active worktree with changes, and a status chip such as `budget limited` / `abandoned` when the task did not close `RESOLVED`), and the timestamp at the right.
2. **Summary** (the why): the closing takeaway, the main body.
3. **Footer**: one compact row, rendered only when there is a diff or a file link. With changes: a compact clickable stat `± N files · <branch> · +A −D` and a **Review changes** button, both → `openDiff('')` (the task total). Then inline links to the closing handoff and to any workspace docs written outside the diff. Without changes: only the file links (the closing handoff and the task's document artifacts, deduped).

The changed-file list is not repeated here: the Changes tab owns it. The model is `resultParts()` → `{ changes, chips, files }`.

**Exactly one Result for every closed task.** `storyItems(task).closing` (`board.js`) selects what closed the task and marks what that card covers; `renderResultCard()` (`models.js`) is the only builder of the card, drawn at the bottom of the stream. A step block is never styled as a Result, and an open task has none. Its summary is the first of: the close REPORT the last `RESOLVE_TASK` names in `refs` (any role, level or state); that record's own summary, unless it is a harness line (`Every route reached done.`, `Closed from the dashboard`, `Task resolved as <outcome>`, …); the latest substantive REPORT (not a person's, not a logic item, not a routing-only planner turn); else the title `Result` with a status chip. The REPORT it shows is not drawn a second time in the stream (a planner's thread still has it).

**Delivery actions on the main timeline.** The task-wide card combines Commit and Merge with a diff pill that opens the task total in Changes. Diff pills on work items open their own diffs. After a merge, the delivery card shows the recorded base, branch, and SHA, with the Result following it when the task closes. A new live worktree brings back the actions when it has changes.

**No git on `/api/state`.** `/api/state` runs no git subprocess per task. Result's diff stat and changed-file list come from `/api/diff?task=T` (which calls `gitstate.task_total`) for the task being viewed, fetched lazily; the rest of the card (summary, chips, file links) comes from board artifacts and verdicts already in the state. Tasks not being viewed show no stat until opened.

**When a task has changes.** `hasChanges(task)` is true whenever `task.worktree || task.merge ||` any item has a `diff_ref`. This covers non-worktree tasks (e.g. merged earlier, or steps that recorded diffs). `/api/diff?task=T` returns `200 {source:'none', files:[], items}` (never 404) for a task without a worktree or merge; `items` lists each step's `diff_ref` and stat so those steps remain reachable by `openDiff(item)`. The footer's diff stat and button are absent when `files` is empty (N=0 rule below).

### Agent context

**[DONE]**

- One shared formatter feeds `after_lines` (`prompting.py`) and `blast bb show`:
  `summary`, then `diff: refs/<task>/<key>.diff (N files, +a/-b)` (omitted when the step has no diff), then form fields, then `handoff:` only when present. `bb show` also prints the task total line.
- Diffs are never inlined in prompts; agents open the ref when they need it.
- `PROTOCOL.md` / `WORKER.md`: a report is a commit: the summary is the message, the diff is recorded automatically, `--attach` only for evidence that does not fit. `reviewer/ROLE.md`: open the diff ref first. `planner/ROLE.md`: route on summaries and stats.
- `forms.py` summary advice is commit style (why + takeaway); the 1500-char cap stays.
- The CLI `--handoff` flag goes away; `--attach` is the single path (see [cli-simplification.md](cli-simplification.md)). Old records with handoff refs still render.

## Wireframes and N=0

**[DONE]**

For the Changes toolbar and keyboard controls see [Inspector toolbar](inspector-toolbar.md#exact-controls-and-placement-changes).

Result card:

```
┌ RESULT  [review: pass] [merged 2172036]          10:42 ┐
│ Why: tree-pair per-step diffs; one Diff view.          │
│ ± 6 files · blast/t33 · +120 −34  [Review changes]     │
│ refs/t33.5-handoff.md  docs/spec.md                    │
└────────────────────────────────────────────────────────┘
```

| N=0 case | Behaviour |
|---|---|
| Step changed no files | No diff ref line for agents, no Diff entry in UI, no `+0 −0`. |
| Task changed no files (docs, decisions), including `source:'none'` | No diff stat, no "Review changes". The footer holds only the handoff and document links. |
| No git / not a repo | `git` absent; same as above. |
| No artifacts and no diff | Result is header and summary alone; no footer. |

Consistency: Timeline, Item Thread, Right Timeline and Result show the same object through `openDiff`; Result differs only by scope.

## Explicit Simplifications and Deletions

**[PARTIAL]**（现行视图已合并，列出的增强项尚未实现。）

Backend (`blast/agents/gitsnap.py`, `blast/agents/runner.py`, `blast/harness/gitstate.py`):
- `gitsnap`: the `commits` loop, `head`/`base` commit fields, diff-against-`HEAD`.
- `runner.py`: the `HEAD` base read at launch (`gitsnap.head(cwd)`); the flat writer in `_record_git`; the per-turn overwrite of `refs/<task>/<key>.diff`.
- `dashboard.py`: its own `pair_runs` loop picking each item's `git` (now `core.runs.item_gits`).
- `gitstate.task_diff`: the three-way sources collapse into one path.

Frontend:
- `story.js`: Diff/Changes inline, `m.changes` mount, `fetchDiff`, `.ch-diff` usage.
- `models.js`: `changesModel`.
- `item-view.js`: local Changes / `th-changes` raw-ref open.
- `dashboard.html`: `openDiffFile`, `diffKey` / `diffOfKey`, the `diff:` file-tab branch; `index.js` `renderDiffFile` export and its test in `tests/integration/js/components.mjs`.
- CSS: `.ch-diff`, `.d-*`, `.th-changes`, and the duplicate `.ch-file` / `.ch-add` / `.ch-del` blocks → one block.

CLI / prompts: `--handoff` flag, its usage text, hint, guard lists and fold code.

Not done (kept small): split view, intra-line highlights (optional later), per-item worktrees, virtualization.

## Open risks

**[PARTIAL]**（共享工作树的结果仍是近似值，大 diff 没有虚拟列表。）

- Shared worktrees stay approximate (`shared` note only).
- Large diffs: size cap and collapse by default; virtualization may be needed later.
- Per-line highlighting misses multi-line strings and comments; accepted for review.
