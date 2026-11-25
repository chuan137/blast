# Blocked item report, blocked task state, and the UI (t59)

When an item's retries run out, the harness should record the real error as the item's report and keep the task open as **blocked** until a person retries or drops the item. This doc proposes the report shape, the task-state change, the API, the UI, an optional proxy change, and the tests. It is based on the `ui-check` findings (t59) and the code at `e8cea16`.

### The problem today (cc-tasks t5)

- **Title cut at a colon**: BLOCKED t5.2 has the title `Retries exhausted (API Error:`.
  - `failed_item_reason` (`blast/harness/admit.py:102-121`) builds `Retries exhausted (<226-char error line>)`.
  - `summary_of` (`blast/core/common.py:194-208`) cuts a title over `SUMMARY_TITLE_MAX_CHARS` (160, `common.py:99`) at the first `[.!?;:]` followed by a space. That is the colon after `API Error`, which leaves the parenthesis unbalanced.
- **No reason in `bb show <task>/<item>`**: `_show_item` (`blast/cli/__init__.py:992-1066`) prints `state blocked` but never prints the BLOCKED record.
- **The task closes**: `on_idle` (`blast/harness/handlers.py:160-163`) returns `Close(ABANDONED, "Director item … is blocked: …")` for a blocked director. The task then drops out of `bb ls` and shows as grey `closed · ABANDONED` on the dashboard.

---

## 1. Report shape

### 1.1 Where the error comes from

- **Stream**: the last finished run's `AGENT_FINISHED.data.result` (claude's final text). This is what `failed_item_reason` already reads through `pair_runs` (`admit.py:104-109`). No new capture is needed.
- **Line choice**: `_error_line` (`admit.py:91-99`) runs over `_meaningful_lines(result)`, which already drops borders and banners. It picks lines in this order:
  1. the **last line that starts with an error marker**: `^(API Error|Error|error|[A-Z]\w*Error|fatal|panic)\b[:\s]`;
  2. otherwise the last line that contains `error` (today's rule);
  3. otherwise the last meaningful line.
  - Rule 1 is new. It stops a later line that only mentions "error" in passing from winning over the real `API Error:` line.
- **No output**: the run recorded no result. The fallback stays as it is today: `Retries exhausted (<outcome>, <subtype>)`.

### 1.2 The title rule

A new pure function `error_title(line, limit=SUMMARY_TITLE_MAX_CHARS) -> str` goes in `blast/core/common.py`, next to `summary_of` (after `:208`).

1. **First sentence**: cut the line at the first sentence end, i.e. `[.!?]` followed by a space and a capital letter, then strip a trailing `.`. A colon is never a cut point.
2. **Fits**: if the result is at most `limit` characters, it is the title.
3. **Too long, use a middle ellipsis**: keep a head of about 60% and a tail of about 40% of `limit - 3`, each cut at a word boundary, joined with ` … `. The head always keeps the status (`API Error: 502`) and the tail keeps the cause (`Connection refused`).
4. **Balanced brackets**: after step 3, look at `()`, `[]` and `<>`.
   - If the head has an opener with no closer, cut the head back to just before that opener.
   - If the tail has a closer with no opener, cut the tail forward to just after that closer.
   - The function checks the final title and never returns unbalanced brackets.

`failed_item_reason` (`admit.py:102-121`) changes in three ways:

- **Title**: `error_title(detail)`. The `Retries exhausted (…)` wrapper goes, because the title states the cause.
- **Points**: the attempt count (`Retries exhausted after N attempts`), then `last run output:` and the run output tail (up to `RUN_RESULT_MAX_CHARS`, as today). `summary_of` splits these into ≤300-char points (`common.py:208`).
- **Title kept whole**: the title is ≤160 characters before `summary_of` sees it, so the colon cut at `common.py:200-207` never fires. `block_item` (`blast/core/blackboard.py:1126-1147`) and `_block` (`blast/harness/scheduler.py:900-914`) do not change.

> Alternative (see Decisions): keep a prefix, `Retries exhausted: API Error: 502 …`. That costs 19 characters, but the dashboard predicate keeps working by title.

### 1.3 Worked example (t5)

The error line is 226 characters:

```
API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>. This is a server-side issue, usually temporary — try again in a moment. If it persists, check your inference gateway (127.0.0.1:58321).
```

| Step | Result |
|---|---|
| Line choice, rule 1 | the line above (it starts with `API Error:`) |
| First sentence | `API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>` |
| Length | **89 ≤ 160**, so no ellipsis |
| Brackets | `<…>` 1/1, `[…]` 1/1, `(…)` 0/0, all **balanced** |

The BLOCKED summary becomes:

```json
{"title": "API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>",
 "points": ["Retries exhausted after 3 attempts",
            "last run output:",
            "API Error: 502 blast learn proxy: upstream: <urlopen error [Errno 61] Connection refused>. This is a server-side issue, usually temporary — try again in a moment. If it persists, check your inference gateway (127.0.0.1:58321)."]}
```

A long-line case for the test: a 300-character first sentence `API Error: 500 upstream overloaded (request req_123, region eu-west-1, …280 chars of detail…) after 3 tries: Connection reset` becomes `API Error: 500 upstream overloaded … after 3 tries: Connection reset`. The head was cut back to before its unclosed `(` (rule 4), so the title fits 160 with balanced brackets. The test asserts the length, the balance, the `API Error: 500` start and the `Connection reset` end.

---

## 2. Task state

### 2.1 A blocked director waits; it no longer closes the task

`on_idle` (`blast/harness/handlers.py:160-163`) changes. Today it reads:

```python
failed = next((b for b in why.blocked if b.role == role), None)
if failed is not None:
    return Close(status, f"Director item {failed.key} ({role}) is blocked: {reason}")
```

Proposed:

```python
if failed is not None:
    if why.kind == "over_budget":
        return Close(BUDGET_LIMITED, f"Director item {failed.key} ({role}) is blocked: {reason}")
    return Wait(f"Director item {failed.key} ({role}) is blocked, waiting for a person to retry or drop it: {reason}.")
```

- **Same pattern as flows**: this mirrors `_flow_idle` (`handlers.py:244-246`) and `_human_idle` (`handlers.py:222-223`).
- **Over budget still closes `BUDGET_LIMITED`**: a retry would spend past the cap. A person can raise the budget and reopen the task.
- **Docstring**: update `handlers.py:137-146` and the module table to match.

### 2.2 What a person does

- **Retry**: `blast bb retry <item>` calls `retry_item` (`blast/core/blackboard.py:1015-1026`), which writes a RETRY. The fold clears the block and restarts `attempts`, so `item_retry_gate` (`admit.py:214-231`) allows the item again. That gives a **fresh attempt count with no core change**. The director item `planner@init` runs again, with the same key and the same `why`.
- **Drop**: `blast bb drop <item>` ends the item. On the next idle, `why.blocked` is empty, so `on_idle` adds a new director item (`planner@stuck-2` or similar) under the usual `max_directors` count.
- **`max_directors` close** (`handlers.py:172-173`): **unchanged**. A director that has been dropped and replaced over and over still ends the task. I agree with the constraint.

### 2.3 Showing "blocked": derive it, do not store it

"Blocked" is **derived from the board, not stored**: an open task (`run != closed`) holding a live blocked item (state `blocked`, not dropped, not cleared by a later RETRY). `run` stays `running`/`idle`, so nothing needs migrating, and a RETRY or DROP clears the state with no extra write. One shared helper goes in `blast/core/items.py`, next to `why_idle` (`:1009`): `blocked_items(task) -> List[Blocked]`, filtered from `why_idle(task).blocked`.

| Surface | Change | Where |
|---|---|---|
| `bb show <task>/<item>` | For state `blocked`, print a `blocked:` section with the last BLOCKED record's title and its points as `- …` lines, before `fields:` | `blast/cli/__init__.py:1062` (via `_last_of(t, "BLOCKED", key)`, as `_attention_lines` does at `:782`) |
| `bb show <task>` | The task header flag reads `blocked`; the blocked item's line shows its title | `_flag` `cli/__init__.py:291-294`; item lines already show the reason |
| `bb ls` | The task now stays open, so it is listed. `_flag` returns `blocked` for an open task with a blocked item, and the existing "blocked or waiting on a person:" block lists `t5/planner@init  blocked: API Error: 502 …` | `_flag` `:291-294`, `_attention_lines` `:771-786` (no change) |
| `bb ls --json` | `flag: "blocked"` (`run` unchanged) | `cli/__init__.py:660-661` |
| `bb watch` | A `blocked` event already prints `t5/planner@init blocked: <reason>`. The reason is now the error title, not `Retries exhausted (API Error:`. No `resolved` event fires, because the task does not close | `_watch_events` `:813-846`, no change |

`_flag` becomes: `"blocked" if t["run"] != "closed" and blocked_items(t) else <today's rule>`. A held/paused task with a blocked item still reads `blocked`, because the person's action is the same.

---

## 3. API (`/api/state`)

**Proposal: a separate `blocked` list per task. `waiting_on_person` stays unchanged.**

- `blast/dashboard.py:295` adds `"blocked": [i["key"] for i in out if i["state"] == "blocked"]` next to `waiting_on_person`.
  - Why separate: `waiting_on_person` means "a human item waits for an answer" (`dashboard.py:283`, `waits_for: "answer"`), and `test_state_exposes_items_and_idle` (`tests/test_dashboard.py:478`) pins `waiting_on_person == []` for a blocked item. The sidebar can still count both lists.
- `items[]` (`dashboard.py:276-290`):
  - `result` stays the BLOCKED title, which is now the error title.
  - New `result_points: [...]` holds the BLOCKED/REPORT summary points, so list rows and tooltips can show the detail without scanning `entries`. Optional: the item card already reads the full summary from entries.
- **No route change**: `POST /api/items/retry` and `POST /api/items/drop` already exist (`blast/server.py:288`, `:724-727`) and call `retry_item`/`drop_items`.

---

## 4. UI

| Piece | Proposal | Where |
|---|---|---|
| **Dot** | `statusDot` returns `dot-blocked` when `task.run !== 'closed' && (task.blocked \|\| []).length`; new CSS `.task-row-dot.dot-blocked { background: var(--accent-amber); }`. This is the same amber as `dot-paused`; add a ring (`box-shadow: 0 0 0 2px var(--accent-amber-soft)`) so blocked and paused look different | `blast/static/app/lib/format.js:9-11`; `blast/static/dashboard.html:249-254` |
| **Label** | `taskStateLabel` returns `Blocked` for the same condition | `format.js:14-17` |
| **Row mode text** | `mode` reads `blocked` before `held`/`auto` | `dashboard.html:1375` |
| **Header pill** | Class `s-blocked` (amber text and border, styled like `s-exploring`) for a blocked open task; the text comes from `taskStateLabel` → `Blocked` | `dashboard.html:1532-1534`, plus CSS beside the other `s-*` rules |
| **Filter** | Add `<option value="BLOCKED">Blocked</option>`; `filteredTasks` adds `if (filter === 'BLOCKED') return t.run !== 'closed' && (t.blocked \|\| []).length;`. The stored `blast-task-filter` (`:2943,2949`) falls back to `ALL` for an unknown value | `dashboard.html:1108-1112`, `:1388-1390` |
| **Waiting-for-a-person list** | `needsYou` drops the `!DIRECTOR_ROLES[it.role]` filter for **blocked** items (it stays for questions); the badge count is `waiting_on_person.length + blocked.length` with the tooltip `Waits for you: t5/planner@init (blocked)` | `blast/static/app/lib/thread.js:701-704`; `dashboard.html:1359-1371` |
| **Blocked report** | The item card already renders amber `.msg-blocked` "Blocked · title + points" (`item-view.js:343-347`). Change its fallback: when `pt.blocked` is missing (a harness BLOCKED outside a run turn), use the item's last BLOCKED entry `summaryText(e.summary)` instead of `item.result` (title only) | `blast/static/app/item-view.js:344-345` |
| **Exhausted divider** | `isRestartsExhausted` matches `action === 'BLOCKED' && author === 'blast'` and drops the `^Retries exhausted` title test, which the new title would not match. The divider text becomes `restarts ran out · <title>`, plus "Retry or drop it" for a director | `thread.js:97-99`; `item-view.js:456` |
| **Retry/Drop for a blocked planner** | `itemActions` returns `['retry', 'drop']` for a blocked item of a `DIRECTOR_ROLES` role (it takes no replies, `thread.js:535`); others keep `['reply', 'drop']`. `story.js` `Actions` already has a Retry button that posts `retry` directly (`story.js:34`) and Drop opens the thread. The composer for a director item (`thread.js:535`) shows the reason "The planner is blocked: retry or drop it." plus Retry/Drop buttons instead of hiding | `blast/static/app/lib/board.js:270-273`; `thread.js:535`; routes `server.py:288` (existing) |
| **Closed-task text** | No change: RESOLVE_TASK "Director item … is blocked" is no longer written for this case (`models.js:316-365`, `text.js:337`) | none |

**Check against a test home**: the implementer serves a throwaway home (`blast-server --home /tmp/… --no-agents --no-embed`) that holds a copy of t5 with the closing RESOLVE_TASK removed and the BLOCKED rewritten by the new `failed_item_reason`. Then confirm the amber dot, `Blocked` pill, Blocked filter, badge, card text and the Retry button, and say what was seen.

---

## 5. Optional: name the upstream in the proxy 502

**Recommend yes.** The t5 text ends with `check your inference gateway (127.0.0.1:58321)`. That is claude's own advice, and it names **the capture proxy's port** (its `ANTHROPIC_BASE_URL`), not the host that refused. The proxy message (`blast/extract/proxy.py:211-213`) only says `upstream: <urlopen error …>`.

- **Change**: `f"blast learn proxy: upstream {srv.upstream} unreachable: {getattr(e, 'reason', e)}"`, giving e.g. `… upstream https://gateway.example:8443 unreachable: [Errno 61] Connection refused`.
  - This also drops the `<urlopen error …>` angle brackets, so the error title gets shorter and has fewer brackets.
- **Scope**: one line plus a test in the proxy tests. The URL is the configured upstream, with no secrets in the path (query strings are not part of `srv.upstream`).

---

## 6. Test plan

| Test | File | Asserts |
|---|---|---|
| `error_title` long line | `tests/test_items.py` (where `summary_of` is tested) | 300-char `API Error: 500 …` line → ≤160 chars, starts `API Error: 500`, ends with the cause, contains ` … `, brackets balanced; t5 line → the 89-char title exactly |
| `failed_item_reason` t5 | `tests/test_admit.py` | title = t5 error title; points hold the attempt count and the full error line; `summary_of` leaves the title untouched |
| Blocked director waits | `tests/test_handlers.py` | update the tests that expect `Close(ABANDONED, …)` for a blocked planner/chair to expect `Wait(…blocked, waiting for a person to retry or drop it…)`; over budget still gives `Close(BUDGET_LIMITED)`; `max_directors` close unchanged |
| Retry resumes the planner | `tests/test_scheduler.py` | planner@init blocked by retries → task stays open (no RESOLVE_TASK) → `retry_item` → `attempts` restarts at 0 and the item is ready |
| CLI | `tests/test_cli.py` | `bb show t/planner@init` prints `blocked:` with title and points; `bb ls` lists the task with flag `blocked`; `--json` has `flag: "blocked"` |
| API | `tests/test_server.py` | `/api/state` for a task with a blocked planner: `run != closed`, `blocked == ["planner@init"]`, `items[].result` = error title, `result_points` holds the output |
| Dashboard | `tests/test_dashboard.py` | update `test_state_exposes_items_and_idle` (`:478`) for `blocked`/`result_points`; served HTML has `dot-blocked`, `s-blocked` and the `BLOCKED` filter option; POST `/api/items/retry` on a blocked planner returns 200 and unblocks it |
| Proxy (if agreed) | `tests/test_extract.py` (proxy tests) | the 502 body names `srv.upstream` |

All existing tests must still pass (`pytest -q`).

---

## Decisions for the person

1. **Title prefix**: drop `Retries exhausted (…)` and make the title the error itself, with the attempt count as the first point, or keep `Retries exhausted: <error>`? **Recommend: drop it.** The title states the cause, and the harness author (`blast`) already marks it as an automatic block.
2. **Blocked over budget**: should a blocked director on an over-budget task still close `BUDGET_LIMITED`? **Recommend: yes, keep that close.** Only the ABANDONED close becomes a wait.
3. **`max_directors` close**: keep it as it is? **Recommend: keep it unchanged.**
4. **Task state stored or derived**: **Recommend: derived** from a live blocked item (`blocked_items`), with no new `run` value.
5. **API shape**: a new `blocked` list versus adding blocked keys to `waiting_on_person`? **Recommend: a new `blocked` list**, plus the optional `items[].result_points`.
6. **Blocked filter option in the sidebar**: **Recommend: add it.** It is cheap, and "Active" still includes blocked tasks.
7. **Planner Retry/Drop in the UI**: offer Retry + Drop on a blocked director item through the existing `/api/items/retry` and `/drop`? **Recommend: yes.**
8. **Proxy 502 names the upstream**: **Recommend: yes**, as a small one-line change in this task.
