# Feature: Human Gates, Questions & Subthread Composer

> **Capability ID**: `feature.item.human_gates`
> **CLI Commands**: `blast bb ask`, `blast bb reply`, `blast bb approve`, `blast bb settle`, `blast bb reject`, `blast bb retry`, `blast bb drop`
> **Web Routes**: `/?project=<id>#<task>` (Inline Action Bar) & `/?project=<id>#<task>/<item>` (Question Card + Docked Composer)
> **HTTP APIs**: `POST /api/items/{reply,approve,resolve,reject,retry,retry-comment,drop}`

## 1. What it is
- Handles every human-in-the-loop gate on the blackboard:
  - **Questions (`ask` / `role=human`)**: Agent yields a question card (`question-card.js`); human can **discuss** (`reply`) without closing, or **settle/answer** (`settle` / `report`) to unblock the parent item.
  - **Approvals (`--approve writes|all`)**: Items awaiting approval expose `Approve` / `Reject`.
  - **Recovery (`retry` / `drop`)**: Blocked items can be retried (optionally with guidance `--prompt`) or dropped (cascading to dependants).

---

## 2. CLI Surface

### How to drive it
```bash
# 1. Setup a task with a working item that asks a human question
blast/skills/verify-blast/bin/run-cli bb declare "Choose cache eviction" --target "Pick policy"
blast/skills/verify-blast/bin/run-cli bb add t1 "Design cache" --role explorer --key design

# Agent asks a question (creates a human question card waiting on the user)
blast/skills/verify-blast/bin/run-cli bb ask --task t1 --item design \
  "Should we use LRU or LFU for the bounded cache?" --json

# 2. Discuss without closing (reply on waiting item stays open)
blast/skills/verify-blast/bin/run-cli bb reply t1 --summary "What is the memory overhead of LFU?" --json

# 3. Settle the question with a final decision
blast/skills/verify-blast/bin/run-cli bb settle t1 --note "Use LRU with maxsize=256" --json

# 4. Block, retry with guidance, then drop a separate item
blast/skills/verify-blast/bin/run-cli bb add t1 "Extra benchmark" --role explorer --key bench
blast/skills/verify-blast/bin/run-cli bb report t1 --item bench --blocked --reason "Missing dataset"
blast/skills/verify-blast/bin/run-cli bb retry t1 bench --prompt "Use synthetic 10k keys" --json
blast/skills/verify-blast/bin/run-cli bb drop t1 bench --reason "Out of scope" --json
```

### Observable Verification (CLI)
- **Exit Code**: `0` for valid actions; `3` if replying to a `dropped` item (`bin/run-cli bb reply t1 bench --summary "hi"` must exit `3`).
- **Discuss vs. Settle Semantics**:
  - After `bb reply` on a waiting question item, the item remains waiting on the user (`COMMENT` recorded, no `REPORT`).
  - After `bb settle --note "..."`, a `REPORT` closes the question item and unblocks parent `design`.
- **Retry & Drop**:
  - `bb retry` clears `blocked` status and records `RETRY` with the guidance prompt.
  - `bb drop` marks `bench` (and any `--after bench` dependants) dropped.

---

## 3. Web UI Surface

### How to reach it
1. Seed a task with a pending question item (`bb ask`) and a blocked item (`bb report --blocked`) via `bin/run-cli`.
2. Open `http://127.0.0.1:18765/?project=demo#t1` for inline story actions, or `#t1/<question-key>` for the subthread view + docked composer.

### How to drive it
1. **Inline Story Actions (`story.js`)**:
   - Locate `[data-act-for="<key>"]` on `#t1`:
     - Waiting approval: click `button[data-act="approve"]` (immediate `POST /api/items/approve`).
     - Blocked item: click `button[data-act="retry"]` (`POST /api/items/retry`), or `button[data-act="drop"]` (opens item view composer focused for reason).
     - Question item: click `button[data-act="reply"]` or `button[data-act="resolve"]`.
2. **Subthread Question Card & Composer (`item-view.js`, `question-card.js`, `composer.js`)**:
   - In `#t1/<key>`, fill form inputs (`.qc-in`, `.qc-opt`) if present, or type in the composer textarea.
   - Click composer action button `.cmp-btn[data-act="<act>"]` (e.g., `reply`, `resolve`, `approve`, `reject`, `drop`).
   - If the action has `confirm: true`, click the armed confirmation button `.cmp-btn[data-act="confirm"]` (or `.cmp-btn[data-act="cancel"]` to abort).

### Observable Verification (Web UI)
- **Network**: Target `POST /api/items/*` returns `200 OK` (or `409`/`400` surfaced cleanly in composer `.notes` if refused).
- **UI State Update**:
  - Question mark in Right Timeline (`.rt-mark.rt-q`) flips from `.is-open` (`!`) to `.is-done` (`✓`).
  - Composer draft clears on success; reply count and status badge update identically on `#t1` and `#t1/<key>`.
- **Screenshot Evidence**: Capture `#t1/<question-key>` showing the rendered question card + composer before and after settling.

---

## 4. Cross-Surface Consistency

- **Pattern A (CLI Seed -> Web Interactive Gate)**:
  - Use `bin/run-cli` to create a task with `--approve all` (or `bb ask`), open `#t1` in browser, click `Approve` or submit an answer via the Composer, then verify `bin/run-cli bb show t1` reflects the exact human decision and author.
- **Pattern B (CLI Refusal Parity with Web)**:
  - Drop an item via CLI (`bb drop t1 bench --reason "done"`), verify the Web UI removes interactive reply controls for `bench` and shows the dropped state with reason.

---

## 5. Gotchas & Known Quirks
- **Free-text next guessing**: Always run the sandbox server with `--no-next-guess` (default in `bin/sandbox start`); otherwise submitting free text in the Web Composer invokes `claude:haiku` in the background.
- **Two-step confirmation**: Composer buttons configured with `confirm: true` do **not** fire the `POST` on the first click — they render an inline `Cancel` / `Confirm` bar (`[data-act="confirm"]`).
- **Draft & quote persistence**: Unsubmitted text in the composer is kept per-item in `store.js` (`drafts`, `quotes`, `forms`), surviving SSE refreshes and task switches.
- **Auto-target single waiting item**: On CLI, `bb approve t1`, `bb settle t1`, and `bb reply t1` omit `KEY` only when **exactly one** item on `t1` is waiting for a person; if multiple wait, pass `KEY` explicitly.
