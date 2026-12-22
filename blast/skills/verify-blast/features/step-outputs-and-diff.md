# Feature: Step Outputs, Worktree Commits & Unified Diff View

> **Capability ID**: `feature.diff.outputs`
> **CLI Commands**: `blast bb declare --worktree`, `blast bb merged`, `blast bb show`
> **Web Routes**: `/?project=<id>#<task>?tab=changes`, `/?project=<id>#<task>?tab=changes&diff=<item>&file=<path>`
> **HTTP APIs**: `GET /api/git?project=<id>&task=<task>`, `GET /api/diff?project=<id>&task=<task>[&item=<key>]`

## 1. What it is
- Tracks per-task and per-step code changes from git worktrees (`.worktrees/<task>` on branch `blast/<task>`), recorded merge commits (`blast bb merged`), and per-run diff snapshots (`refs/`).
- Renders one unified, syntax-highlighted Diff viewer (`blast/static/app/changes.js`) in the right panel's `Changes` tab alongside deliverable-first step outputs in the Story and CLI `bb show`.

---

## 2. CLI Surface

### How to drive it
```bash
# 1. Declare a worktree-backed task
blast/skills/verify-blast/bin/run-cli bb declare "Add subtract helper" \
  --target "Add sub(a, b) to calc.py with test" --worktree

# 2. Construct the task's git worktree & commit directly (fast lane, no LLM agent needed)
REPO="${BLAST_VERIFY_DIR:-/tmp/blast-verify}/repo"
git -C "$REPO" worktree add -q -b blast/t1 .worktrees/t1
cat >> "$REPO/.worktrees/t1/calc.py" <<'PY'


def sub(a: int, b: int) -> int:
    return a - b
PY
git -C "$REPO/.worktrees/t1" add calc.py
git -C "$REPO/.worktrees/t1" -c user.name=verify -c user.email=verify@example.com \
  commit -q -m "Add sub() helper"

# 3. Inspect task changes via CLI
blast/skills/verify-blast/bin/run-cli bb show t1

# 4. Merge branch into main, remove worktree, and record merge commit
git -C "$REPO" merge -q --no-ff blast/t1 -m "Merge blast/t1"
git -C "$REPO" worktree remove .worktrees/t1
blast/skills/verify-blast/bin/run-cli bb merged t1 --json
blast/skills/verify-blast/bin/run-cli bb show t1
```

### Observable Verification (CLI)
- **Exit Code**: `0` for `bb declare --worktree`, `bb show`, and `bb merged`.
- **`bb show` Contract**:
  - While worktree exists: prints `worktree: .worktrees/t1 (branch blast/t1)` and `task changes:` summary with `live worktree`, modified file count, and `+A -D` stats.
  - After `bb merged t1` and worktree removal: `bb show t1` still displays `task changes:` sourced from `merged <short-sha>` so the diff remains reviewable.
- **API Contract**:
  - `GET /api/diff?project=demo&task=t1` returns `200 OK` with `source: "worktree"` (before merge) or `source: "commit"` (after `bb merged`), `files: [{path: "calc.py", status: "modified", added: ..., deleted: ...}]`, and `items: [...]`.

---

## 3. Web UI Surface

### How to reach it
1. Deep-link directly to the Changes tab: `http://127.0.0.1:18765/?project=demo#t1?tab=changes`.
2. Or open `#t1`, toggle the right panel via `#inspector-open-btn` (shortcut `]`), and click `button.rt-tab[role="tab"]` labeled `Changes`.

### How to drive it
1. **Source switcher**: Change `.dv-pick` (`select[aria-label="Diff source"]`) between `Task total` (`""`) and individual step runs (when step diff refs exist).
2. **File controls**:
   - Click `.dv-file[data-path="calc.py"] .dv-file-h` to collapse/expand a file.
   - Toggle `.dv-fold-all` (`Collapse all` / `Expand all`), `.dv-wrap` (`Wrap`), and `.dv-wide` (`Wide`).
   - When >1 file changed, use `.dv-jump` (`.dv-jump-f[data-path="..."]`) to jump to a file.
3. **URL synchronization**: Switching source or jumping to a file updates the hash query (`&diff=<item>&file=<path>`).

### Observable Verification (Web UI)
- **Header & Pill**: `.dv-sum` displays file count and `+A −D`; `.dv-pill` displays `live worktree · blast/t1` before merge and `merged <8-char-sha>` after `bb merged`.
- **Syntax & Word Diff**: `.dv-file[data-path="calc.py"]` renders dual line-number gutters (old | new), sign column, syntax highlighting, and word-level highlights (`.dv-w`) on modified line pairs.
- **Shared Worktree Banner**: `.dv-shared` only appears when a step actually overlapped with a concurrent writer in the same worktree (`shared: true`), never on clean single-writer runs.
- **Screenshot Evidence**: Capture `.dv` in default and `.dv-wide` modes; verify zero console errors and `GET /api/diff` returning `200`.

---

## 4. Cross-Surface Consistency

- **Pattern A (Live Worktree -> Merged Commit Continuity)**:
  1. Verify `#t1?tab=changes` shows `calc.py` diff with pill `live worktree · blast/t1`.
  2. Merge and remove the worktree via git + `bin/run-cli bb merged t1`.
  3. **Verify**: Reload/SSE refresh updates `.dv-pill` to `merged <sha>` while keeping the exact same `calc.py` hunks and line stats matching `bin/run-cli bb show t1`.
- **Pattern B (No-Worktree Task Fallback)**:
  - Declare a non-worktree task (`bb declare "Docs only"` without `--worktree`); verify `GET /api/diff` returns `source: "none"` and the UI displays the clean empty state (`.dv-note`) rather than an error.

---

## 5. Gotchas & Known Quirks
- `bb declare --worktree` validates that the project root is a git repo, but does **not** create `.worktrees/<task>` immediately (the harness creates it when an agent runs). For fast CLI-driven UI tests, create `.worktrees/<task>` on branch `blast/<task>` with `git worktree add` as shown above.
- Large diffs (> `300` lines per file, `LARGE = 300` in `changes.js`) and binary files start collapsed with a `Show N diff lines` button (`.dv-more`).
- File jump strips (`.dv-jump`) only render when `files.length > 1`, and start folded when `files.length > 6` (`JUMP_OPEN_MAX = 6`).
