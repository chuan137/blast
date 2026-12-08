# Blocked item report, blocked task state, and the UI (t59)

**[DONE]**

代码依据：[blast/harness/admit.py](../../blast/harness/admit.py) · [blast/harness/handlers.py](../../blast/harness/handlers.py) · [blast/dashboard.py](../../blast/dashboard.py)。

A blocked director keeps the task open until a person intervenes. The t5 example records the original failure.

### Original failure (cc-tasks t5)

**[DONE]**

At t5 the truncated error title hid the cause and the blocked director closed the task. The report below keeps the cause in its headline.

## 1. Report shape

**[DONE]**

### 1.1 Where the error comes from

**[DONE]**

- **Stream**: the last finished run's `AGENT_FINISHED.data.result` (claude's final text). This is what `failed_item_reason` already reads through `pair_runs` (`admit.py:104-109`). No new capture is needed.
- **Line choice**: `_error_line` (`admit.py:91-99`) runs over `_meaningful_lines(result)`, which already drops borders and banners. It picks lines in this order:
  1. the **last line that starts with an error marker**: `^(API Error|Error|error|[A-Z]\w*Error|fatal|panic)\b[:\s]`;
  2. otherwise the last line that contains `error` (today's rule);
  3. otherwise the last meaningful line.
  - Rule 1 is new. It stops a later line that only mentions "error" in passing from winning over the real `API Error:` line.
- **No output**: the run recorded no result. The fallback stays as it is today: `Retries exhausted (<outcome>, <subtype>)`.

### 1.2 The title rule

**[DONE]**

The pure function `error_title` lives in `blast/core/common.py`.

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

### 1.3 Worked example (t5)

**[DONE]**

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

**[DONE]**

A blocked director makes `on_idle` return `Wait`, including when the budget is exhausted. Reply, retry or drop through the item commands. Retry clears the block and resets the attempt count. The director uses one persistent item keyed by its role. A later automatic wake is subject to the budget and the consecutive-wake cap.

The task keeps its stored `run`. `blocked_items(task)` derives its blocked items from the board. Closing a task clears its projected attention lists.

## 3. API (`/api/state`)

**[DONE]**

`GET /api/state` includes separate `blocked` and `waiting_on_person` key lists. Each item exposes its result headline and `result_points`. Use `POST /api/items/retry` or `POST /api/items/drop` for recovery.

## 4. UI

**[DONE]**

The dashboard projects the block from the item and its report. The item thread displays the reason and recovery controls. See [work-item-ui-unification.md](work-item-ui-unification.md) for the card and thread rules.

## 5. Proxy errors name the upstream in the proxy 502

**[DONE]**

The capture proxy includes the configured upstream and the connection failure in its 502 error body (`blast/extract/proxy.py`).

## 6. Test plan

**[DONE]**

The corresponding regression cases are in `tests/test_admit.py`, `tests/test_handlers.py`, `tests/test_cli.py` and `tests/test_dashboard.py`.
