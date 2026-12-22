# Feature: Work Item Flow, Forms & Cross-View Consistency

> **Capability ID**: `feature.item.flow`
> **CLI Commands**: `blast bb add`, `blast bb yield`, `blast bb report` (`--form-json`, `--field`, `--attach`, `--blocked`), `blast bb show`
> **Web Routes**: `/?project=<id>#<task>` (Main Story) <-> `/?project=<id>#<task>/<item>` (Subthread Detail) <-> `/?project=<id>#<task>?view=timeline`
> **HTTP APIs**: `GET /api/state?project=<id>`, `GET /api/ref?project=<id>&path=...`, `POST /api/items/report`

## 1. What it is
- Models multi-step work as form-backed **Work Items** (`ITEM` -> `YIELD` / `REPORT` / `BLOCKED`) with dependency ordering (`--after`, `--next`, `--staged`), structured form fields (`--form-json` / `--field`), and attached markdown deliverables (`--attach`).
- Enforces the core **1 Entity = 1 Mental Model** invariant across CLI `bb show`, the Main Timeline (`story.js`), and the Subthread View (`item-view.js`).

---

## 2. CLI Surface

### How to drive it
```bash
# 1. Declare task and add chained work items (note: `--next` targets must already exist at add time, or be passed at `report` time)
blast/skills/verify-blast/bin/run-cli bb declare "Refactor calc module" --target "Clean helpers"
blast/skills/verify-blast/bin/run-cli bb add t1 "Audit calc.py" \
  --role explorer --key audit
blast/skills/verify-blast/bin/run-cli bb add t1 "Implement clean helpers" \
  --role implementer --key fix --after audit --staged

# 2. Submit a structured REPORT with required explorer@1 `findings` field + inline deliverable attachment
blast/skills/verify-blast/bin/run-cli bb report t1 --item audit \
  --summary "calc.py has two pure functions ready for refactor" \
  --field findings="calc.py:4 add() and multiply() are pure and have unit tests in test_calc.py" \
  --field recommendation=proceed \
  --attach "## Findings\n- add() and multiply() have full test coverage" \
  --next fix --json

# 3. Test yield (nested child item) and blocked state
blast/skills/verify-blast/bin/run-cli bb yield t1 --item fix \
  --summary "Need quick check before editing" \
  --items '[{"key":"check-types","goal":"Verify type annotations","role":"explorer"}]' --json

blast/skills/verify-blast/bin/run-cli bb report t1 --item check-types \
  --blocked --reason "mypy not installed in sandbox" --json

# 4. Inspect task and single item
blast/skills/verify-blast/bin/run-cli bb show t1
blast/skills/verify-blast/bin/run-cli bb show t1 --item audit --full
```

### Observable Verification (CLI)
- **Exit Code**: `0` for valid transitions; `3` if reporting on a dropped item or passing an invalid state transition.
- **State Activation**: Reporting `audit` with `--next fix` activates staged item `fix` (visible in `bb ls --items` and `bb show t1`).
- **Attachment Persistence**: `--attach` saves `refs/<entry>-handoff.md` under `$BLAST_HOME/projects/demo/refs/` and records it in the report's `refs` array.
- **Hierarchy & `N = 0` Check**: `bb show t1 --item audit` prints one unified item record (goal, form fields, summary, refs) with zero phantom replies.

---

## 3. Web UI Surface

### How to reach it
1. Open Main Story view: `http://127.0.0.1:18765/?project=demo#t1`.
2. Click an item card (`[data-eid="item:audit"]`) or navigate directly to `http://127.0.0.1:18765/?project=demo#t1/audit`.
3. Switch to compact Timeline view via `#view-menu-btn` -> `#mode-btn-timeline` (or `#t1?view=timeline`).

### How to drive it
1. On `#t1` (Main Story): inspect the `audit` completed row, `fix` yielded parent with nested `check-types` blocked child.
2. Click `audit` to open `#t1/audit` (Subthread View):
   - Verify `#item-crumb` displays breadcrumb + back link (`← Back to timeline`).
   - Verify right panel renders `RightTimeline` (`button.rt-tab[role="tab"]` with `Timeline` active) and shows nested item indentation (`.rt-item.is-nested`).
3. Click an attached `refs/...` link to open the file viewer tab (`&tab=files`) via `GET /api/ref`.

### Observable Verification (Web UI)
- **Cross-View Entity Invariant (Paired Snapshot)**:
  - Compare `audit` on Main Story (`#t1`), Subthread (`#t1/audit`), and Right Panel Timeline (`.rt-item`): title, role badge, status mark, and reply count must match `bin/run-cli bb show t1 --item audit`.
- **`N = 0` Degenerate Case**:
  - On `#t1/audit` (0 replies, 1 report), the view renders the item's structured result cleanly without duplicating the primary report as a chat message and without an empty discussion divider.
- **Blocked State**: `check-types` shows blocked indicator and `Retry` / `Drop…` actions in `[data-act-for="check-types"]`.
- **Network**: `GET /api/state` and `GET /api/ref` return `200 OK`; zero console errors.

---

## 4. Cross-Surface Consistency

- **Pattern A (CLI Multi-Item Graph -> Web Visual Audit)**:
  - Construct a 4-item DAG (done + yielded parent + blocked child + staged) in <200ms via `bin/run-cli`, then open `#t1` and `#t1/audit` to capture paired screenshots of Main Story vs. Subthread vs. Right Timeline.
- **Pattern B (Ref Link Round-Trip)**:
  - Attach a markdown file via `bin/run-cli bb report ... --attach @file`, click the rendered ref link in the Web UI, and confirm the rendered content matches the file on disk under `$BLAST_HOME/projects/demo/refs/`.

---

## 5. Gotchas & Known Quirks
- `blast bb add` refuses director roles (`planner`); use `explorer`, `implementer`, `reviewer`, `chair`, `discussant`, or `human`.
- `blast bb add` binds the role's default form template (`blast/core/forms.py`) automatically; `bb report` exits `3` if required fields are missing:
  - `explorer@1`: requires `findings` (`text`); optional `recommendation` (`proceed|rework|stop`).
  - `reviewer@1`: requires `verdict` (`pass|fail`); optional `findings`.
  - `implementer@1`: optional `files` (creator) and `pr` (worker).
  - `chair@1`: requires `decision`; `discussant@1`: requires `stance`; `human@1`: requires `summary`.
- `--next <key>` validates that `<key>` already exists on the task; either add staged downstream items before linking `--next` on `bb add`, or specify `--next <key>` on `bb report`.
- Clicking `#task-title-text` while in `#<task>/<item>` calls `closeItem()` and scrolls back to `[data-eid="item:<key>"]` on the Main Story.
- Staged items (`--staged`) stay visually marked as planned (`.is-planned` in `right-timeline.js`) until an upstream item's `--next` activates them.
