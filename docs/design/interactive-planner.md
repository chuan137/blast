# Interactive Planner & Task Drive Mode

**[DONE]**

See [per-turn director items](per-turn-director-items-plan.md) and [item threads](item-threads.md).

## 1. Problem

A person can direct work manually or ask an agent to plan it. Each instruction needs its own visible status, answer and history, even when it arrives during another run or while a question is still open.

## 2. Core Model

Each task selects a director role. Each instruction or autonomous wake creates one top-level item for that role. The task runs at most one director at a time. Workers may run concurrently.

| Setting | Values | Default (`bb declare`) | Controls |
|---|---|---|---|
| `run` | `draft` \| `running` \| `paused` \| `closed` | `draft` (`--running`, alias `--auto`, starts it) | Whether the scheduler executes ready worker items and pending director turns. A `running` task's director is **on duty**. |
| `director` | `planner` \| `chair` \| `none` | `planner` (`bb add --new`: `none`) | Who directs the task. `none`: a person does; ready items and `next` chains run, then the task waits. |

A person-directed task executes ready work and waits on drain or block. Sending a task message puts the planner on duty. A directed task can also start a turn in response to a worker stop or a budget limit. Completed routes wait for human review and closure.

## 3. Rules & Mechanics

**[DONE]**

### 3.1 Settings and Lifecycle (`core/settings.py`)

**[DONE]**

见 [任务设置文件、run 状态与关闭和重开规则](board-messages-events.md#task-state-and-settings)。

### 3.2 Director items and sessions

`blast bb msg TASK TEXT`, `POST /api/tasks/message` and direct execution instructions addressed to a director create an ITEM such as `planner@1` or `chair@2`. Keys increase per task and role, including dropped turns. The API returns the record `id` and the new `item` key. A message starts a draft. Paused and closed tasks require resuming first.

The ITEM carries the author, Markdown `input_prompt`, typed refs and `why.kind = message`. Metadata under `why` preserves `via`, `fresh`, `reply_to` and close intent (`side = close`). Comments stay in their target thread. An autonomous turn records its own reason and evidence. Retries, failure recovery and yield returns stay on the original item.

A new turn may resume the latest compatible successful session of the same top-level role in this task. A fresh instruction starts a new session and prevents later turns from falling back across that boundary. Each start records actual session reuse and input sources. A user message resets the consecutive autonomous wake count (default limit 10).

When a turn dispatches a flow with children, that ITEM *is* the branch's container root (`role: None` semantics): children's `parent` points to it, and on reopen the continuation steps attach back to the same ITEM. A message turn may answer with a summary, dispatch work, ask a person or request closure. The planner can yield to a human card. An autonomous RESOLVED report requires confirmation belonging to that turn. A pending close request shows as closing until it settles, is dropped or the task closes. The result belongs to the report that closed the task.

### 3.3 Scheduler and Planner Coordination

| Event | Scheduling decision |
|---|---|
| Another instruction arrives during a director run | Show it immediately and queue by board event order |
| An earlier director is waiting for human input | Leave the card open and admit the next instruction |
| A card is answered | Queue the original item's continuation at the answer event |
| A turn blocks or is dropped | Let later instructions run. A retry takes its place at the retry event |
| A directed task starts empty or unseen worker results drain or stall it | Create a start, drained or stuck turn if eligible |
| New route stop while other branches run | Check the branch wake rules below |
| Repeated scan with no new input, or latest director blocked | Wait for input |
| Budget exhausted | Give the mandatory final turn priority |

Readiness follows the board, so restart preserves queue order. Admission rechecks eligibility under the task lock. The queue is independent of worker dependencies (`after`). Automatic wakes wait for active or runnable directors and deduplicate by basis record. Guide children stay in worker scope.

Ordinary director closure is refused under the write lock while accepted instructions are queued. The director can report without closing and let the next turn run. Closure needs a new request later. Mandatory budget closure records a DROP and reason for each cancelled instruction atomically with closure.

#### Branch-level wake (`reconcile_stops`, `handlers.wake_reasons`)

**[DONE]**

`reconcile_idle` runs only when the whole task is idle, so a slow item or an open approval card on one thread must not stall routing on another. While the task is **not** idle, the scheduler also calls `reconcile_stops(state)`:

- An **unseen route stop** is a worker item whose `parent` is `None` or an `open` dispatching trigger container (a director turn root), whose latest terminal `REPORT` / `BLOCKED` lands after the start of the director's latest successful non-comment run, and which is `blocked`, a failed review (`challenges`), a dead end (prefilled `next` resolved empty), or `done` with empty `next_chosen` and no item waiting on it (`after`).
- When the task `is_directed_task`, the director is not active, `not over_budget`, and `consecutive_auto_wakes < max_directors`, it returns `Wake(role, why.kind="route_stop", basis_id=<latest stop record>)`. Stops the director has already seen never re-wake it.

#### Director-turn container: persistent holder, `ready` event

**[DONE]**

A **director-turn container** (a director item that has dispatched children, `isDirectorContainer`) has **no close/reopen terminal state** — it is a persistent holder. The harness uses level-triggered reconcile:

- The container `C` remains open as long as it is the active branch root. Children may always declare `next: "done"` (they end their own thread). Adding children to `C` is independent of any `ready` event.
- When all of `C`'s children are settled (done/dropped) and `C`'s own next gate is unexecuted, the harness emits a `wake_reasons` entry with `kind="ready"`. `reconcile_stops` picks this up and wakes the planner branch-level — without waiting for global idle — to execute the next gate.
- On the next gate the container's REPORT (its `result` / Deliverable) provides **context for that gate**, not a signal that the container has finished.

### 3.4 Incremental Planning Policy (`prompts/planner/ROLE.md`, `/blast` `SKILL.md`)

**[DONE]**

Both the headless Planner and interactive agents using `/blast` follow one rule:

- **File only the step(s) whose inputs are already known.** For a feature or investigation, file the first unblocked step (typically one `explorer` or spike) and omit `next`. Do not pre-file speculative downstream chains (`explorer → human → implementer → reviewer`) whose goals depend on the first step's result.
- **One phase at a time.** When a goal spans several phases (a multi-phase plan doc, or "Phase 1 → 4"), the Planner files and drives only the current phase (its implement → review steps), reports back, and plans the next phase only after the current one has passed; it never pre-files every phase up front. This is the planner's default policy in `prompts/planner/ROLE.md`: a task prompt does not need to ask for it.
- **Flat for one goal, threads for several.** A single-goal task stays flat (`parent: null` steps, zero thread roots). For ≥ 2 independent multi-step directions, the Planner's dispatching trigger item serves as the container root of each direction, and each direction's steps are filed with `parent: "<trigger item key>"`; each thread gets its own scoped `reviewer` (`next: {"pass": "done", "fail": null}`); a cross-thread `reviewer` (`after` both direction containers) is added only when threads share interfaces/files.
- **Reactive `next: null`, not `yield`.** For unknown paths or rework the Planner files only the known step (always omitting `next` on `explorer` steps) and ends its turn; it never `yield`s thread steps. When the step stops, `reconcile_stops` wakes it and it appends follow-ups with the same `parent`. Workers `yield` only for in-step needs of their own role; `explorer` / `reviewer` never `yield` `implementer` items (`prompts/WORKER.md`).

  > 补充：yield 目标受角色的 `yields_to` 白名单限制（chair → discussant、implementer → explorer、`bb ask` → human；未写时默认 `(自己, human)`），review 由 implementer 的 `review` role 字段自动驱动，见 [form-role-fields.md](form-role-fields.md)。
- **Park cleanly on terminal review; ask only on real design choices.** On a final phase's terminal `reviewer`, the Planner sets `"next": {"pass": "done", "fail": null}` so passing parks at `Wait` (`routes_done`) and surfaces the `ChangesCard` (`Review` / `Commit` / `Merge` / `Close`) without an extra Planner turn. `blast bb ask` is reserved for genuine design/product decisions—never `"done? merge? commit?"`. Closing `RESOLVED` remains human-confirmed: the engine refuses `--close RESOLVED` on an unconfirmed autonomous turn (§3.2), while `blast bb commit` / `blast bb merge` run only when explicitly requested by the user.
- **Sync `/blast` skill CLI syntax.** Update `.claude/skills/blast/SKILL.md` and `blast/skills/blast/SKILL.md` to drop removed flags (`--handoff`, `--payload`, `--target`, `--kind manual`, `bb hold|release`) and document `--goal`, `--constraint`, `--ref`, `--attach`, `blast bb msg`, single-axis `run` (`declare --running`, `bb add --new ... --running`), and `blast set --director none|planner`.

### 3.4a Materials list in every first prompt (`agents/manifest.py`)

**[DONE]**

Worker and director prompts carry goal, constraints, this turn's request and an untrusted `<materials>` list. Report bodies are not inlined; the agent picks what to read.

- **Row:** `source | change since the last run | one-line summary | size | blast bb ref refs/<task>/<file>`. An upstream REPORT is written to `refs/<task>/<stem>.report.md` (`file_stem`: one name per item key), so every command also works through the sandbox gateway.
- **Which entries:** upstream (`after`, `before`), the director's decision items (stopped, blocked, dead-end, failed-review, and `changed` since the `observed_cursor`), and on a fresh session the item's own last REPORT, diff and tests ref.
- **Review increment:** a reviewer also gets `refs/<task>/<stem>.incr.diff`, the reviewed files from the last reviewed tree to the current one (`agents/review.py`). Without a verifiable baseline only the full diffs are listed.
- **Bounds:** `MANIFEST_ROWS = 24`. Only attached files are cut; the list then says how many and points at `blast bb refs`.
- **Disclosure ledger (`agents/ledger.py`):** AGENT_STARTED `disclosed` records each material sent (`line`, `summary` or `full`, report id, file hash, increment `base`). A session has read a material only in its own `ok` runs, inline in full or through `blast bb ref`. A summary does not count, nor does a read of different content. What a person's reply points at is always expanded.
- **Omission:** only a resumed session gets a short row (source and command) for an unchanged material it has read. Fresh, isolated and rebuilt runs get every row.
- **Lost session:** a `resume_failed` run makes the next automatic run fresh, with every row (no row budget) and the yield or handoff return the failed run was given. A person's reply still tries to resume and fails as before; `fresh` starts over.
- **Safety:** only files under `refs/<this task>/` are listed or read.

### 3.5 Timeline, threads and CLI

Each top-level director item gets one timeline card with its own input, status, output and link to its thread. The thread retains prompt snapshots, sessions, child cards and reports. The dashboard and CLI distinguish queued work from a turn waiting for human input. Worker progress excludes top-level directors.

Legacy singleton items remain readable as one card with their original history, including HUMAN_REPLY and WAKE. Pending replies and unfinished yields continue in place. New instructions always create numbered items and share admission with legacy runs.

<a id="task-composer"></a>

### 3.6 Docked Task Composer & Play/Pause Drive Control (`#item-dock`, `composer.js`)

**[DONE]**

The scrolling `PlannerBox` card inside `#view-thread` is **deleted**. Instead, the Main Timeline reuses `#item-dock` — the exact same docked bottom slot that `#view-item` already uses — so **Center = Conversation + Action** (always reachable without scrolling) and **Right (`#right-inspector`) = Read-only Context & Evidence** (`Timeline`, `Files`, `Changes`).

Inside `#item-dock`, one `run` control sits in the composer footer row beside `Send` (`taskDockModel`, `lib/thread.js`): one button per `run` state.

| Task state | Footer status | Drive button (`POST /api/tasks/config`) | Composer input |
|---|---|---|---|
| **Draft** (`run: draft`) | `Draft · not started` | **`▶ Start`** (`{ state: 'start' }`) | Active (`Message planner… (a message starts the task)`) |
| **Running, directed** (`run: running`) | `Planner · on duty` | **`⏸ Pause`** (`{ state: 'pause' }`) | Active (`Message planner… (queues after current turn)`) |
| **Running, person-directed** (`director: none`) | `Running · you direct it` | **`⏸ Pause`** (`{ state: 'pause' }`) | Active (`Message planner… (@item, [[ref]])`) |
| **Paused** (`run: paused`) | `Paused · nothing new starts` | **`▶ Resume`** (`{ state: 'resume' }`) | Hidden (resume first) |
| **Closed** (`run: closed`) | `Closed · <OUTCOME>` | **`Resume`** (`{ state: 'resume' }`) | Hidden (resume first) |

When all active worker items finish (`drained_waiting`), a collapsible **`ChangesCard`** (`stream.js`) renders at the end of the Main Timeline stream above the dock (`Review` / `Commit` / `Merge` / `Close`), rather than inside `#item-dock`:

```text
End of Main Timeline stream (only when drained_waiting):
┌─────────────────────────────────────────────────────────────────────────┐
│ ✓ Ready to merge · 3 files +120 −15       [Review] [Commit] [Merge] [Close] │
└─────────────────────────────────────────────────────────────────────────┘

Docked at #item-dock — Running, directed (`run: running`):
┌─────────────────────────────────────────────────────────────────────────┐
│ ┌─────────────────────────────────────────────────────────────────────┐ │
│ │ Message planner… (@item, [[ref]])                                   │ │
│ └─────────────────────────────────────────────────────────────────────┘ │
│ Planner · on duty · [⏸ Pause]                                    [Send] │
└─────────────────────────────────────────────────────────────────────────┘
```

- **Director selector (`planner` / `chair` / `none`)** stays on the task Settings page rather than cluttering every task's composer bar.
- **The harness never changes `run` or `director` behind the user's back** (except a message putting a `director: none` task's planner on duty); when `routes_done` parks at `Wait`, the `ChangesCard` appears at the end of the stream and the user chooses to `Commit` / `Merge` / `Close`, message the Planner, or `⏸ Pause`.

---

## 4. Scenarios

1. A person adds a worker to a task with `director: none`. It finishes and waits for review without spending a planner turn.
2. `planner@1` asks for a decision. A new task message launches `planner@2`. If the person answers the card during that run, `planner@1` resumes after it finishes.
3. A close request starts `planner@3`. Another message creates `planner@4` before the close report. The report must leave the task open for `planner@4` unless mandatory budget closure applies.

## 5. Simplifications

The board holds both the queue order and the conversation history. Each new trigger uses one ITEM. Historical singleton records need no migration or separate timeline assembly.
