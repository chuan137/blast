# BLAST Architecture Document

**Document Version:** 3.9 (Messages and Events; Projects: Partitioned Working Memory, Shared LTM)  
**Status:** Provisional (Peer-Reviewed) (Fully Implemented in [`blast/core/`](blast/core/): Blackboard Subsystem & Turn Loop, Event-Log Long-Term Memory (LTM) Subsystem with `events.vecs.f32` Binary Sidecar, Multi-Clause BM25 IDF Hybrid Retrieval, `MEMORY.md` View Renderer, Deterministic Learning IDs, `MEMORY`/`SUPERSEDE` Folding & Validation, Torn-Line Repair, `blast-server`; Provisional Thresholds & Latency Figures on [`benchmarks/ltm_eval.py`](benchmarks/ltm_eval.py))  
**Date:** 2026-11-07  
**Topic:** Single-Agent Turn Loop, Budget-Bounded Blackboard & Event-Log Long-Term Memory (LTM)  

---

## 1. Executive Summary

BLAST is a lightweight, file-backed shared memory and blackboard designed for agent workflows. All persistent state resides in `$BLAST_HOME` (default: `~/.blast`) using append-only files synchronized via POSIX file locking (`fcntl.flock`). Working memory (one directory per task: board, settings, `refs/`) is partitioned per **project** under `projects/<id>/tasks/t<n>/`; long-term memory stays at the home root and is shared by every project (§2.1).

This document defines the architecture of the **Blackboard Subsystem** (each task's `board.jsonl`, working memory) and the **Long-Term Memory (LTM) Subsystem** (`events.jsonl` + `events.vecs.f32` + `MEMORY.md`, distilled semantic/episodic knowledge):

1. **Immutable Board & Event Log:** All records are append-only; current state (active ideas, derived memory status) is reconstructed by folding the log.
2. **Autonomous Turns:** In each discrete turn or empirical spike, the agent reads current board context and decides *for itself* what action to take (hypothesize, benchmark, critique).
3. **Dual-Layered Decider:** Every turn terminates with an explicit Decider evaluation. Deterministic hard-stop rules (budget exhaustion, stalled findings, target answered) run *before* any LLM judgment. The Decider logs its verdict and remaining budget directly to the board.
4. **Bounded Context Growth:** Additive fields (`turn`, `summary`, `refs`) enable checkpoint compaction. A turn reads only the latest summary plus subsequent entries, keeping prompt context bounded ($O(1)$) while preserving the complete raw log for auditability and model fine-tuning.
5. **Event-Log LTM with Binary Vector Sidecar & Hybrid Retrieval:** Distilled learnings from resolved tasks are consolidated into a slim append-only `events.jsonl` (`MEMORY` and `SUPERSEDE` records), backed by an append-only `float32` binary sidecar (`events.vecs.f32`) and a deterministically generated, lazily refreshed `MEMORY.md` view. Queries combine clean `summary` dense embeddings, multi-clause max-pooling, and code-aware BM25 IDF coverage (across `summary` + `tags`), achieving **36.8–37.5 ms cold / 3.2–4.0 ms warm** for scoped queries (`444` active docs) and **54.2–57.7 ms cold / 6.0–9.5 ms warm** for unscoped queries (`8,000` active docs) at 10,000 records ([`benchmarks/ltm_eval.py`](benchmarks/ltm_eval.py)).
6. **Board-Recorded Runs:** `AGENT_STARTED` / `AGENT_FINISHED` records (see [`blast/core/runs.py`](blast/core/runs.py)) record process lifecycle on a task. The harness selects work and owns scheduling capacity; the board lock only orders durable writes.
7. **Complete-First, Append-Only Logs:** `events.jsonl`, `events.vecs.f32` and every task's `board.jsonl` are never truncated, rewritten or `os.replace`d at runtime; retire memories only with `SUPERSEDE`. `resolve_task` validates the task is still open and commits its record (with the planned learnings) under the board's `LOCK_EX`; a rejected call writes nothing. Learnings are pushed after the commit with `exist_ok` under the events lock, and `recover_learnings()` re-pushes any ids a crash left missing, so every step is idempotent and needs no task lock.

---

## 2. The BLAST System

BLAST consists of two complementary components:

```
┌─────────────────────────────────────────────────────────────┐
│ 1. Blackboard (tasks/t<n>/board.jsonl)                     │
│    Working memory: turns, spikes, decisions, agent runs    │
└──────────────┬──────────────────────────────▲───────────────┘
               │ (Consolidation)               │ (Recall)
               ▼                               │
┌─────────────────────────────────────────────────────────────┐
│ 2. LTM (events.jsonl + events.vecs.f32 + MEMORY.md)        │
└─────────────────────────────────────────────────────────────┘
```

1. **Blackboard (`tasks/t<n>/board.jsonl`)**: Shared conceptual whiteboard (working memory) for exploring ambiguous tasks, proposing ideas, running empirical spikes, recording decisions across turns, and recording agent runs.
2. **Long-Term Memory (`events.jsonl` + `events.vecs.f32` + `MEMORY.md`)**: Append-only log of `MEMORY` and `SUPERSEDE` records folded into active knowledge per `repo` scope, backed by a binary `float32` vector sidecar, hybrid dense + code-aware BM25 IDF search, and a generated `MEMORY.md` view.

### 2.1 Projects: Partitioned Working Memory, Shared LTM (Implemented in `blast/core/projects.py`)

One `$BLAST_HOME` serves many repos. Component 1 belongs to a project; component 2 is shared (full rationale, alternatives and limitations: [`docs/design/projects.md`](docs/design/projects.md)):

```
$BLAST_HOME/
  events.jsonl  events.vecs.f32  MEMORY.md     LTM: one store, scoped by repo
  projects/<id>/
    project.json                               {"id", "name", "repo", "repos", "roots": [abs paths], "created"}
    tasks/t<n>/                                one directory per task, claimed with mkdir:
      board.jsonl  settings.json  refs/        its board (one lock), run settings, attachments
```

1. **Physical partition, not a `project` field.** Each project has its own log files, so isolation holds by construction: a replay, a lock and a write touch only that project, and a stray record can never land on another project's board. Archiving a project is a directory move. The append-only record schemas of §4 are unchanged.
2. **Explicit registration, no default.** `blast project init <id>` (`init_project`) registers a project; ids match `^[a-z0-9][a-z0-9._-]{0,63}$`. A root directory belongs to one project; nested roots are allowed. Registry changes (`init`, `add-root`, `add-repo`, `migrate`) are serialised by `flock` on `projects/.lock`; `project.json` is written via `os.replace`.
3. **Resolution order:** explicit (`--project`, `BlastEngine(project=...)`) → `$BLAST_PROJECT` → the project whose deepest root contains the current directory (CLI and hooks only). An unresolved blackboard or task call raises `NoProjectError`; it never falls back to a shared board. `BlastEngine(project="")` is explicitly unbound and serves LTM only.
4. **Project = default LTM scope (single or multi-repo).** A project's primary `repo` (where `repos` defaults to the root directory names and can be extended via repeatable `--repo` or `blast project add-repo`) is stamped onto learnings written by `resolve_task` unless the learning names its own, along with `project_id`. CLI reads (`mem query`, `bb show --ltm`) default to matching any repo in `project.repos`; `--scope all` widens. LTM records keep their `repo` scope semantics (§6.1), so two projects sharing a repo share its memories.
5. **Ids are per project.** Task and entry ids are unique only within a project. `deterministic_learning_id` is therefore seeded with `<project>/<task or task id>`: without it, two projects resolving a task of the same name derive the same learning ids, and the second project's learnings are skipped as already written.
6. **Refs:** entry ids (`t12.3`, older `b_...`) resolve on that task's board only (`t12`'s `board.jsonl` is the one opened), and `refs/<task>/<file>` resolves to `tasks/<task>/refs/<file>`; any other relative path, and path traversal out of the task's `refs/`, is refused; `e_...` and `MEMORY.md` resolve in the shared LTM; `<project>:<ref>` reaches another project of the same home.
7. **Agents and humans:** `blast wrap` appends the session's project and open tasks to Claude's system prompt; the `Stop` hook checks every project, since a session may write to another project with `--project`. One `blast-server` serves all projects: `/api/projects`, and `?project=` (or a `project` body field) on state, live and write endpoints, optional while the home has a single project.
8. **Migration (pre-project layout, deleted in projects-plan Phase 3):** `blast project migrate <id>` renames a pre-project home's root `blackboard.jsonl` and `refs/*` into `projects/<id>/` (under the old file's lock), so records and `refs/...` strings stay byte-identical and valid. It refuses to merge into a project that already holds data.

---

### 2.2 Python package boundaries

- [`blast/core/`](blast/core/): board and memory APIs, record validation, and log-derived
  projections. `core.runs.pair_runs()` pairs persisted run events without inspecting
  processes or making scheduling decisions.
- [`blast/agents/`](blast/agents/): role identities and adapters, process execution,
  liveness, timeout expiry, session resumption, and orphan recovery. Runtime helpers
  live in `agents.runs`; the runner uses the board API for atomic lifecycle writes.
- [`blast/harness/`](blast/harness/): work selection, admission, retry/progress policy,
  capacity, scheduling, scheduled calls/effects, and Stop-hook obligations.
- [`blast/flows/`](blast/flows/): flow composition over the harness APIs.

Dependencies point downward: flows use the harness; the harness uses agents and core;
agents use core. Core imports neither agents nor harness. The legacy
`python -m blast.agents` entry point is only a CLI adapter to
`python -m blast.harness`; existing commands and child Stop-hook commands still work.

Python callers now import decisions, admission, scheduling, calls, and hooks from
`blast.harness` instead of `blast.agents`. Role identities remain in `blast.agents`.
`BlastEngine.last_run_session()` is replaced by
`agents.runs.last_session(board_entries, ...)`; `BlastEngine.reconcile_runs()` is
replaced by `agents.runs.reconcile_runs(board, task, ...)`. Core retains `claim_run`,
`start_run`, and `finish_run` as atomic board transitions. No stored record format or
scheduling behavior changes.

---

## 3. Core Philosophy: Budget-Bounded Turn Deliberation

> **Superseded (2026-11-21).** Item-less deliberation turns, the decider check and turn budgets (`bb record`, `bb decide`, `bb extend`, `declare --budget`) are removed. Work runs as items driven by the harness; see [work-item forms](docs/design/work-item-forms.md). This section, the `budget_max_turns` / `EXTEND_BUDGET` notes in section 4 and the turn rules in 7.1 describe old boards, which still load read-only.

### 3.1 Why Conversational Agent Loops Fail

Traditional multi-agent frameworks often enforce conversational rounds or master-slave routing:
- **The "Chatty Agent" Trap:** Agents chatting back and forth generate massive transcripts that consume context windows without making forward progress.
- **Sycophantic Continuations:** When asked *"Should we continue exploring?"*, LLMs almost invariably say *"Yes"*, inventing minor open questions and draining tokens.
- **Premature Concurrency:** Multi-agent swarms attempting simultaneous read-write access introduce unnecessary race conditions and distributed locking complexity when sequential spikes are far more effective.

### 3.2 The Single-Agent / Multi-Turn Lifecycle

To guarantee forward progress and bounded costs, BLAST structures exploration into discrete turns:

```
┌────────────────────────────────────────────────────────────────────────┐
│ Turn n                                                                 │
│                                                                        │
│ 1. Read Board        2. Autonomous Action          3. End-of-Turn Check│
│ ┌──────────────┐     ┌───────────────────────┐     ┌──────────────────┐│
│ │ Replay state │ ──> │ Agent inspects state  │ ──> │ Decider checks:  ││
│ │ & constraints│     │ & takes 1 action:     │     │ • Hard stops     ││
│ └──────────────┘     │ • Propose idea        │     │ • Goal satisfied?││
│                      │ • Run empirical spike │     │ • Budget hit?    ││
│                      │ • Critique / refine   │     │ -> Stop or Turn+1││
│                      └───────────────────────┘     └──────────────────┘│
└───────────────────────────────────┬────────────────────────────────────┘
                                    │ (Append record to the task's board.jsonl)
                                    ▼
```

1. **Read Board:** The agent reads the latest summary checkpoint plus subsequent entries, loading target objectives, boundary constraints, and previous findings.
2. **Autonomous Action:** The agent determines its next best action:
   - Introduce an architectural hypothesis (`PROPOSE`).
   - Run an experimental benchmark or code spike and record empirical data (`SPIKE_RESULT`).
   - Critique or endorse an existing idea based on empirical evidence (`CRITIQUE`).
3. **End-of-Turn Decider Check:** The Decider evaluates whether to continue or terminate.

### 3.3 Mechanical Hard-Stop Rules (Before LLM Judgment)

To prevent runaway loops, the Decider applies **mechanical rules first**:
1. **Budget Exhausted:** If `turns_used >= budget_max_turns`, execution stops immediately. The best empirically verified candidate is committed or the task is marked as budget-limited.
2. **Stagnation Guard:** If no new findings, empirical spike data, or distinct proposals occurred over the last $N$ turns (default: 2), execution stops.
3. **Target Answered:** If the agent explicitly flags the target problem as solved and all constraints are satisfied, exploration terminates early.

Only if all mechanical guards pass does an optional LLM decider evaluate whether an additional spike is genuinely justified. By default, the decider operates with a **negative continuation bias**: it stops unless a specific, high-uncertainty empirical question remains that fits within the remaining turn budget. *(Note: Optional `confidence` and `confidence_delta` fields on proposals/critiques are informational agent annotations only and are never used by mechanical stop rules.)*

---

## 4. Blackboard State Machine & JSONL Schema

All blackboard operations append immutable JSON objects to the task's `$BLAST_HOME/projects/<id>/tasks/t<n>/board.jsonl` (§2.1). Complete state is reconstructed by replaying the log sequentially.

### 4.1 Messages and Events

Every record in a task's `board.jsonl` has a `kind` (design: [`docs/design/board-messages-events.md`](docs/design/board-messages-events.md)):

| kind    | what | actions | id |
|---------|------|---------|----|
| `msg`   | what an agent or person said or decided | `PROPOSE`, `SPIKE_RESULT`, `CRITIQUE`, `DECIDER_CHECK`, `CHECKPOINT`, `COMPACT_SUMMARY`, `REPORT`, `BLOCKED`, `ASK`, `HUMAN_REPLY`, `ITEM`, `DROP`, `RETRY`, `HOLD`, `RELEASE`, `APPROVE`, `RESOLVE`, `RESOLVE_TASK` (authoritative list: `blast/core/common.py`) | `tN.1`, `tN.2`, ... (no gaps) |
| `event` | task metadata and runtime bookkeeping | `TASK_CREATED`, `TASK_UPDATED`, `TASK_SETTINGS`, `ITEM_UPDATED`, `HARNESS_STEP`, `AGENT_STARTED`, `AGENT_FINISHED` | `tN#1`, `tN#2`, ... |

Both series are per task and independent; the id field is `id`. `blast.core.common.new_record` refuses a message written as an event and the other way round, and checks each kind's and action's required fields. Turn accounting, agent prompts and `blast bb show` read messages only (`bb show --all` interleaves events); readers filter on `kind`, never on action lists. Task metadata (title, target, constraints, tags, budget, `max_cost_usd`, status) is replayed from `TASK_CREATED` and `TASK_UPDATED`, plus the status changes messages imply (`RESOLVE_TASK`). References use `started` (the AGENT_STARTED event id, on AGENT_FINISHED). Events may reference messages; messages never reference events. No backward compatibility: boards written before this scheme are not read.

Every message carries:
* **`turn` (integer, optional):** The 1-indexed turn number within the task.
* **`summary` (string, Markdown):** The message's only text field. Its first line (or first sentence, when it is a single line) is the headline: bounded board reads and dashboard cards show only that; the rest elaborates on the headline rather than restating it. Capped at 1,500 characters; longer material belongs in an attached `refs/<task>/` file. Events have no summary: readers render them from their fields (`blast.core.event_text`).
* **`refs` (list of strings):** Explicit references to prior message ids (e.g., `["t3.2"]`), memory IDs (e.g., `["e_a1f10f0f89c2"]`), or relative artifact file paths (e.g., `["refs/t3/t3.4.md"]`, stored in `tasks/t3/refs/`) that this message builds upon or supersedes. Prefix any of these with `<project>:` to cite another project of the same home.

### 4.2 Record Types & Schemas

#### `TASK_CREATED` (event)
Creates a task (`budget_max_turns` is the standard field name).

**Ids.** Every task has a per-project number N and is shown as `tN`. `declare_task(None, ...)` names the task `tN` outright; a hand-written id stores `"number": N` in its TASK_CREATED event. A message of task N is `tN.<k>`, an event `tN#<k>`, k counting from 1 in each series; the task's TASK_CREATED is `tN#1`.

```json
{
  "id": "t3#1",
  "task": "t3",
  "kind": "event",
  "action": "TASK_CREATED",
  "author": "architect-agent",
  "title": "Select Cache Eviction Policy for Embedded Runtime",
  "target": "Choose an eviction strategy meeting strict memory and zero-C-extension constraints",
  "constraints": [
    "Max RSS memory 16MB",
    "Zero external C-extensions",
    "POSIX flock safe"
  ],
  "tags": [],
  "budget_max_turns": 3,
  "timestamp": 1792008000.0
}
```

#### `TASK_UPDATED` (event)
Changes task metadata: `changes` maps each changed field to its new value (`blast bb set --tag/--untag` writes the new `tags`; on old boards, the removed `blast bb extend` wrote the new `budget_max_turns` and `status: EXPLORING`; `blast bb merged` the `merge` record `{commit, from, base, branch}`). An optional `reason` keeps the person's note.

```json
{"id": "t3#2", "task": "t3", "kind": "event", "action": "TASK_UPDATED", "author": "human",
 "changes": {"budget_max_turns": 5, "status": "EXPLORING"}, "reason": "One more spike", "timestamp": 1792008500.0}
```

#### `PROPOSE`
Proposes an architectural design, hypothesis, or policy.

```json
{
  "id": "t3.1",
  "task": "t3",
  "kind": "msg",
  "action": "PROPOSE",
  "author": "perf-agent",
  "status": "PROPOSED",
  "turn": 1,
  "summary": "Pure-Python OrderedDict LRU with periodic compaction.\n\nEnforce a max size and compact every 1,000 writes; zero C dependencies.",
  "refs": [],
  "timestamp": 1792008100.0
}
```

#### `SPIKE_RESULT`
Records empirical benchmark or test execution findings.

```json
{
  "id": "t3.3",
  "task": "t3",
  "kind": "msg",
  "action": "SPIKE_RESULT",
  "links": [{"relation": "tests", "id": "t3.1"}],
  "author": "benchmark-agent",
  "turn": 2,
  "summary": "OrderedDict LRU peaks at 11.8MB RSS (<16MB) at 48k ops/sec.\n\nWorkload: 100k items; full run in refs/t3/t3.3.md.",
  "refs": ["refs/t3/t3.3.md"],
  "data": {"peak_rss_mb": 11.8, "throughput": 48000},
  "timestamp": 1792008200.0
}
```

#### `CRITIQUE`
Applies peer or self-review to an active idea.

```json
{
  "id": "t3.4",
  "task": "t3",
  "kind": "msg",
  "action": "CRITIQUE",
  "links": [{"relation": "reviews", "id": "t3.1"}],
  "author": "reviewer-agent",
  "critique_type": "ENDORSEMENT",
  "turn": 2,
  "summary": "Spike data proves compliance with the 16MB memory boundary.",
  "refs": ["t3.3"],
  "timestamp": 1792008250.0
}
```

#### `DECIDER_CHECK`
Logs the deterministic or judged decision at the conclusion of each turn.

```json
{
  "id": "t3.2",
  "task": "t3",
  "kind": "msg",
  "action": "DECIDER_CHECK",
  "author": "claude-explorer",
  "verdict": "CONTINUE",
  "turn": 1,
  "budget_remaining": 2,
  "summary": "Idea proposed but empirical memory verification needed in Turn 2.",
  "refs": ["t3.1"],
  "timestamp": 1792008300.0
}
```

#### `CHECKPOINT`
Replaces earlier turn context with a cumulative summary to keep board reads bounded while preserving the append-only audit log.

```json
{
  "id": "t3.5",
  "task": "t3",
  "kind": "msg",
  "action": "CHECKPOINT",
  "author": "cleaner-agent",
  "summary": "Cumulative summary through Turn 2: ...",
  "turn": 2,
  "timestamp": 1792008350.0
}
```

#### `RESOLVE_TASK`
Terminates task deliberation and establishes the canonical solution.

```json
{
  "id": "t3.6",
  "task": "t3",
  "kind": "msg",
  "action": "RESOLVE_TASK",
  "author": "claude-explorer",
  "status": "RESOLVED",
  "chosen_idea_id": "t3.1",
  "turn": 2,
  "summary": "Adopt OrderedDict LRU with periodic compaction.",
  "refs": ["t3.1", "t3.3"],
  "timestamp": 1792008400.0
}
```

---

## 5. Bounded Context Reads & Compaction

To ensure agents do not incur unbounded token costs as deliberation logs grow:

1. **Checkpointing:** An agent can run `blast bb checkpoint` after a turn is decided. It appends a non-empty cumulative summary; it is rejected while a turn is awaiting a decision.
2. **Turn Read Resolution:** When `get_task_turn_context(task)` prepares the prompt context for Turn $t$:
  - It reads the task's messages only (events never reach a prompt) and finds the most recent `CHECKPOINT` (or `COMPACT_SUMMARY`).
   - It loads that summary as the foundational baseline (the task's target when there is none).
  - It appends only messages written *after* that checkpoint.
3. **Full Audit Log Retained:** Checkpointing never deletes entries; older raw records remain permanently on disk in the task's `board.jsonl` for auditability, debugging, and training data generation.

---

## 6. Long-Term Memory (LTM) Subsystem (`events.jsonl` + `events.vecs.f32` + `MEMORY.md`)

While a task's `board.jsonl` serves as **working memory** within a task, the **Long-Term Memory (LTM)** subsystem preserves validated constraints, architectural decisions, and postmortem learnings across tasks and sessions. All threshold and latency figures below are reproducible via [`benchmarks/ltm_eval.py`](benchmarks/ltm_eval.py).

### 6.1 Storage Layout, Scope Definition & Validated Folding

To avoid the `545 ms` JSON float parsing bottleneck at 10,000 records while keeping the event log append-only and human-inspectable, LTM state is split across three files in `$BLAST_HOME`:

```
events.jsonl     (Slim append-only source of truth: MEMORY & SUPERSEDE records)
events.vecs.f32  (Append-only raw float32 vector sidecar indexed by vec_offset/vec_dim)
     │
     │  fold active memories per repo scope + _FoldCache
     ▼
MEMORY.md        (Deterministically generated, lazily refreshed read-only view)
```

1. **`events.jsonl` (Source of Truth & Validated `SUPERSEDE` State Machine):**
   - Contains two v1 record types: `MEMORY` and `SUPERSEDE` (`VOTE` is deferred to v2).
   - **48-Bit IDs & $O(1)$ Normal Writes (Implemented in `blast/core/memory.py`):** Event IDs use 12 hex characters (`e_<12hex>`, 48 bits, collision probability $\approx 1.8 \times 10^{-7}$ at 10k records). Normal `push_memory()` calls (`memory_id=None`) are $O(1)$ appends under `LOCK_EX` and **never fold the log** (`test_push_event_does_not_fold_log_on_normal_write`).
   - **Scope Definition:** A memory's canonical scope is `repo`. Within-scope deduplication matches exact `repo`. Read queries specify `filter_repo` (string, list of strings, or `None` as a wildcard).
   - **Derived Status & `SUPERSEDE` Validation (Implemented in `blast/core/memory.py`):** Lifecycle status (`ACTIVE`, `SUPERSEDED`, `DEPRECATED`) is **never mutated in place**; it is derived by folding `events.jsonl` (`BlastEngine._load_memories`). When `supersede_memory(old_id, new_id, ...)` runs under `LOCK_EX`, it validates:
     1. `old_id` exists as a `MEMORY` record and its folded status is `ACTIVE` (rejects dangling `old_id`, double-supersession, and superseding an already-deprecated memory).
     2. If `new_id is not None`: `new_id != old_id`, `new_id` exists as a `MEMORY` record, and `new_id` is currently `ACTIVE` (which also makes supersession cycles $A \to B \to A$ impossible).
     - Any violation raises `SupersedeError(ValueError)`.
   - Legacy records without a `"type"` field or with inline `"embedding"` arrays remain 100% backward-compatible.

   ```json
   {"id": "e_a1f10f0f89c2", "type": "MEMORY", "category": "constraint", "summary": "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.", "tags": ["rockchip", "hardware-dma", "stride"], "repo": "vision-driver", "task_id": "task-quantize", "provenance": {"task": "t_09e46cde", "entry_id": "b_2cc28e39", "task_id": "task-quantize"}, "author": "worker-vision", "embed_model": "all-MiniLM-L6-v2", "vec_offset": 0, "vec_dim": 384, "payload": {}, "timestamp": 1792115800.0}
   {"id": "e_99b01c2d44e1", "type": "SUPERSEDE", "old": "e_0696eced11a0", "new": "e_77d23a1099b4", "reason": "Default gRPC port migrated to 9443 in v2", "author": "worker-backend", "timestamp": 1792115900.0}
   ```

2. **`events.vecs.f32` (Append-Only Binary Vector Sidecar) & In-Process `_FoldCache`:**
   - Stores raw `float32` vectors. Each `MEMORY` record stores `"vec_offset"` (starting `float32` index: `file_bytes // 4`) and `"vec_dim"` (`len(vec)`), allowing models of different dimensions (e.g., 64-dim `FakeEmbedder` in unit tests and 384-dim `all-MiniLM-L6-v2`) to coexist safely without row-stride misalignment.
   - Shrinks `events.jsonl` 26× at 10,000 records (`75.72 MB` $\rightarrow$ `2.92 MB`).
   - **In-Process `_FoldCache`:** `BlastEngine` caches the folded active memory dict, contiguous `float32` vector matrix view, and pre-tokenized dual-token sets in memory keyed on `(events_file.stat().st_size, vecs_file.stat().st_size)`. Because both files are strictly append-only, any write increments the byte size and invalidates the cache in $O(1)$ time without extra cache files on disk.

3. **`MEMORY.md` (Lazily Refreshed Read-Only View):**
   - Deterministically rendered from the active memory fold, grouped by `repo` scope and `category`, with one line per active memory and its `[e_xxxxxxxxxxxx]` ID.
   - **Lazy Generation:** Rather than rewriting `MEMORY.md` on every `push_memory()` call, `render_memory_view()` refreshes `MEMORY.md` lazily on read (or explicit call) only when `MEMORY.md` is missing or its `st_mtime_ns < events_file.stat().st_mtime_ns`, using atomic write-to-temp + `os.replace()`.

### 6.2 Write Path: Clean `summary` Embeddings, Provisional Dedup & Deterministic Two-File Idempotency

1. **Clean `summary` Dense Embeddings + Lexical `tags` (Why Dense Prefixes Were Dropped):**
   - `push_memory()` embeds the raw `summary` directly (`embedder.encode([summary])[0]`), while indexing optional `tags` into the BM25 IDF lexical token set.
   - **Empirical Verification (`benchmarks/ltm_eval.py` $\rightarrow$ `M2_S3_N3_retrieval_splits`):** Across 48 queries (split into 24 Dev and 24 Held-Out Test, with `assert len(q_toks & d_toks) == 0` enforced on all 6 `jargon_zero_overlap` queries), raw `summary` embeddings + lexical `tags` achieved the **exact same accuracy** as `"[repo | category] summary (tags)"` prefixed embeddings in both **Scoped (`filter_repo` set: Held-Out `F1 = 0.9565`, Recall `11/12`, Precision `1.0000`)** and **Unscoped (`filter_repo=None`: Held-Out `F1 = 0.9565`, Dev `F1 = 0.9167`)** regimes, while avoiding within-scope cosine inflation (`neg_max = 0.4901` vs. `0.5932`) and query/document encoding asymmetry.
2. **Write-Time Dedup / Supersede Candidate Check (Provisional Thresholds):**
   - Evaluated across 24 same-scope pairs in [`benchmarks/ltm_eval.py`](benchmarks/ltm_eval.py) (`M1_N2_dedup_24_pairs`), `find_similar_memories()` flags active memories in the same `repo` scope as conflict/supersede candidates using the **provisional rule** (calibrated on `all-MiniLM-L6-v2` raw summaries, where `pos_cos ∈ [0.7248, 0.9577]` and `neg_cos ∈ [0.0786, 0.4901]`):
     $$\text{cos}(v_{\text{new}}, v_{\text{active}}) \ge 0.72 \quad \lor \quad \big(\text{cos}(v_{\text{new}}, v_{\text{active}}) \ge 0.55 \;\land\; \text{Jaccard}(T_{\text{new}}, T_{\text{active}}) \ge 0.30\big)$$
     *(If contextual prefixes are used, the corresponding provisional rule is $\text{cos} \ge 0.78 \lor (\text{cos} \ge 0.65 \land \text{Jaccard} \ge 0.30)$. Both score `F1 = 1.00` on the 24-pair synthetic benchmark and should be re-validated on production logs.)*
   - **`on_conflict` Policy on `push_memory()` (Exact-Text Only for `skip_exact`):**
     - `"skip_exact"` (default): skips **only** when an active memory in the same `repo` scope has **identical normalized text** (`" ".join(summary.lower().split())`), returning the existing `id`. It **never** auto-skips based on a cosine threshold (because single-parameter updates like port `8443 -> 9443` reach `cos = 0.9667`; `benchmarks/ltm_eval.py` verified that `cos >= 0.92` falsely drops `1/6` parameter updates whereas exact normalized text drops `0/6`).
     - `"ignore"`: always appends a new `MEMORY` record.
     - `"raise"`: raises `DuplicateMemoryError` attaching the candidate list from `find_similar_memories()` when any active memory in scope satisfies the similarity rule above, allowing the caller to pick `SUPERSEDE` or `ADD`.
3. **Two-File Consolidation with Deterministic Learning IDs (Implemented in `blast/core/memory.py`):**
   - Because `events.jsonl` and a task's `board.jsonl` use separate file locks, cross-file consolidation (`resolve_task`) uses **deterministic 48-bit learning IDs** (`BlastEngine.deterministic_learning_id(source_id, index)` $\rightarrow$ `e_<sha256(f"{source_id}:{index}")[:12]>`) in a 2-phase write order (board first, then memory):
     - **Phase 1 (the task's `board.jsonl` under `LOCK_EX`):** Validate the task is open and append the `RESOLVE_TASK` record with the planned `learnings` and `"learning_ids": learning_ids` embedded. `source_id` is `<project>/<task>:<RESOLVE_TASK id>`, so ids derive from the committing message.
     - **Phase 2 (`events.jsonl` under `LOCK_EX`):** For each learning $i$, call `push_memory(..., memory_id=deterministic_learning_id(source_id, i), exist_ok=True)`.
     - **Exact Idempotent Crash Recovery (`test_deterministic_learning_id_idempotent_retry`):** If a process crashes after Phase 1 before Phase 2, `recover_learnings()` re-pushes the missing ids; the push checks `event_id in self._load_memories(f)` under `LOCK_EX` and returns the existing `event_id` without duplicating records or relying on fuzzy cosine matching.

### 6.3 Read Path: Multi-Clause, Code-Aware IDF Hybrid Retrieval

To address the four failure modes of naive vector search (bare identifier blind spots, linear blend dilution, multi-clause averaging, and cross-terminology mismatch), LTM read retrieval operates in two regimes without any LLM in the loop:

1. **Small Scope (`< 50` active memories when loading broad Turn-1 scope context):**
   - Injects the full `repo` scope section from `MEMORY.md` directly into Turn 1 context and returns the injected memory IDs as `ltm_refs` in the turn context (nothing is written to `TASK_CREATED.refs`).
2. **Targeted Query / Large Scope (`>= 50` active memories):**
   - **Clause Decomposition:** Splits multi-goal queries (`target` / `constraints`) on `[.;\n]+` into clauses $C = \{c_1, \dots, c_m\}$ and batch-encodes them in one pass.
   - **Code-Aware Dual Tokenization & BM25 IDF:** Tokenizes both intact lowercased symbols (`sys_gettid`, `rk3588`) and split `snake_case` / `camelCase` / alphanumeric sub-tokens (`sys`, `gettid`, `rk`, `3588`) across `summary` + `tags`, weighting each token $t$ across the $N$ active memories in scope by:
     $$\text{IDF}(t) = \log\left(1 + \frac{N - df(t) + 0.5}{df(t) + 0.5}\right), \qquad \text{idf\_cov}(c, d) = \frac{\sum_{t \in c \cap d} \text{IDF}(t)}{\sum_{t \in c} \text{IDF}(t)}$$
   - **Per-Clause Max-Pooling:** Computes $\text{cos}_{\max}(C, d) = \max_{c \in C} \text{cos}(c, d)$ and $\text{idf\_cov}_{\max}(C, d) = \max_{c \in C} \text{idf\_cov}(c, d)$.
   - **Provisional Disjunctive Gate & Non-Diluting Ranker:** Admits candidates satisfying:
     $$\text{cos}_{\max}(C, d) \ge 0.35 \quad \lor \quad \text{idf\_cov}_{\max}(C, d) \ge 0.40$$
     and ranks admitted memories by:
     $$\text{score}(C, d) = \text{cos}_{\max}(C, d) + 0.35 \cdot \text{idf\_cov}_{\max}(C, d)$$
   - **Dev vs. Held-Out Benchmark Results ([`benchmarks/ltm_eval.py`](benchmarks/ltm_eval.py)):**
     - **Within-Repo Scoped (`filter_repo` set):** Dev `F1 = 0.9565` (`11/12` positive recall, `12/12` negative rejection); Held-Out Test **`F1 = 0.9565`** (`11/12` positive recall, `12/12` negative rejection, Precision = `1.0000`).
     - **Cross-Repo Unscoped (`filter_repo=None`):** Dev `F1 = 0.9167` (`11/12` positive recall, `11/12` negative rejection); Held-Out Test **`F1 = 0.9565`** (`11/12` positive recall, `12/12` negative rejection). *(Thresholds `0.35 / 0.40 / 0.35` are provisional and calibrated on this 48-query synthetic suite.)*

---

## 7. Implementation Specification (`blast/core/`)

Both Blackboard and Long-Term Memory capabilities integrate directly into `BlastEngine` ([`blast/core/engine.py`](blast/core/engine.py), composed of `BlackboardMixin` in `blackboard.py` and `MemoryMixin` in `memory.py`) without requiring external modules or daemons:

```python
class BlastEngine(BlackboardMixin, MemoryMixin):
    # Signatures are abridged; the code is authoritative. Optional keyword
    # arguments not shown here are listed in the module named in each comment.

    # --- Task & Blackboard Methods (blast/core/blackboard.py) ---

    def declare_task(self, task: Optional[str], title: str, target: str = "", ...,
                     summary, refs, metadata, exist_ok, tags, auto, max_cost_usd,
                     kind, approve, author="agent") -> str:
        """Append a TASK_CREATED event under flock; task=None names it tN."""

    def record_turn(self, task, action, summary="", confidence=None, turn=None,
                    refs=None, author="agent", *, links, critique_type, before_write) -> str:
        """Append an agent contribution (PROPOSE | SPIKE_RESULT | CRITIQUE) for the current turn."""

    def decide_turn(self, task, verdict, summary, turn=None, budget_remaining=None,
                    refs=None, author="agent", target_answered, max_stagnant_turns) -> str:
        """Append DECIDER_CHECK; mechanical stops prefix "[Mechanical Stop: RULE] "."""

    def checkpoint_task(self, task, summary, refs=None, author="agent") -> str:
        """Append a cumulative CHECKPOINT after the current turn is decided."""

    def resolve_task(self, task, summary, chosen_idea_id=None, status="RESOLVED",
                     turn=None, learnings=None, refs=None, author="agent", before_write=None) -> str:
        """Phase 1: commit RESOLVE_TASK (with learnings / learning_ids) under the board lock.
        Phase 2: push the learnings with deterministic_learning_id + exist_ok=True."""

    def get_blackboard_state(self, task: Optional[str] = None) -> Dict[str, Any]:
        """Replay one task's board (or every tasks/*/board.jsonl) and return the state dict (tasks, entries, ideas)."""

    def get_task_turn_context(self, task, repo=None, include_ltm=...) -> Dict[str, Any]:
        """Return bounded context for the next turn: latest summary checkpoint + subsequent entries (+ LTM, `ltm_refs`)."""

    # --- Long-Term Memory (LTM) Methods (blast/core/memory.py) ---

    @staticmethod
    def deterministic_learning_id(source_id: str, index: int, ...) -> str:
        """Deterministic 48-bit ID e_<sha256[:12]> used for recovery."""

    def push_memory(self, summary, category="observation", author="agent", repo=None,
                    project_id=None, session_id=None, task_id=None, payload=None,
                    memory_id=None, exist_ok=False, tags=None, supersedes=None,
                    on_conflict="skip_exact",  # 'skip_exact' (exact text only) | 'ignore' | 'raise'
                    on_supersede_conflict=...) -> str:
        """Binary sidecar append, deterministic ID recovery, tags, supersedes, on_conflict."""

    def supersede_memory(self, old_id, new_id=None, reason="", author="agent") -> str:
        """Validate under LOCK_EX that old_id is an ACTIVE MEMORY and new_id (if given) a distinct
        ACTIVE MEMORY, then append SUPERSEDE."""

    def find_similar_memories(self, text, repo=None, tags=None, query_vec=None, ...) -> List[Dict[str, Any]]:
        """Write-time dedup check: active memories in repo scope meeting the provisional rule
        cos >= 0.72 or (cos >= 0.55 and jaccard >= 0.30)."""

    def query_memories(self, query_text, top_k=5, filter_repo=None, filter_task_id=None,
                       filter_category=None, active_only=True, gate..., hybrid_idf_weight=...) -> List[Dict[str, Any]]:
        """Multi-clause decomposition, code-aware dual tokenization, BM25 IDF coverage,
        max-pooling, and provisional disjunctive gate."""

    def render_memory_view(self, force: bool = False) -> str:
        """Lazily fold active memories from events.jsonl and atomically write MEMORY.md
        when events.jsonl is newer than MEMORY.md (or when force=True)."""
```

### 7.1 State Derivation Rules

When `get_blackboard_state()` replays a task's `board.jsonl`:
- **Current Turn:** Highest `turn` recorded on any record for the task.
- **Active Ideas:** Status is taken from the `PROPOSE` record itself and never changed afterwards.
- **Task Status:** `EXPLORING` until a `RESOLVE_TASK` record sets its `status` (`RESOLVED`, `ABANDONED` or `BUDGET_LIMITED`); a budget extension reopens it.
- **Turns Remaining:** $\max(0, \text{budget\_max\_turns} - \text{turns\_used})$ (`turns_used` counts distinct action turns)..

When LTM folds `events.jsonl` (`BlastEngine._load_memories`):
- **Active Memories:** Every `MEMORY` record starts as `ACTIVE`. Each validated `SUPERSEDE` record marks `old` as `SUPERSEDED` (when `new` is an event ID) or `DEPRECATED` (when `new` is `null`).
- **Vector Resolution:** If `"vec_offset"` and `"vec_dim"` are present, slice `events.vecs.f32[vec_offset : vec_offset + vec_dim]`; otherwise fallback to inline `"embedding"`.

---

## 8. Reliability, Concurrency & Crash Resilience

1. **Atomic File Locking & Durability Scope:** All reads use `fcntl.flock(f, fcntl.LOCK_SH)`; all writes use `fcntl.flock(f, fcntl.LOCK_EX)` with immediate `flush()`. This guarantees **process-crash consistency** (surviving `SIGKILL` or unhandled exceptions); power-loss durability across OS kernel buffer cache requires optional `os.fsync()`.
2. **Process-Crash-Safe Sidecar Ordering:** On `push_memory()`, under `LOCK_EX` on `events.jsonl`:
   - Step 1: Append `float32` bytes to `events.vecs.f32` and `flush()`, capturing `vec_offset = pre_vecs_size // 4` (the pre-write size, after padding the sidecar to 4-byte alignment).
   - Step 2: Append the JSON record to `events.jsonl` and `flush()`.
   - If a process crashes after Step 1 before Step 2, unreferenced floats at the tail of `events.vecs.f32` are harmlessly bypassed on subsequent writes because every subsequent record computes its own `vec_offset = current_file_size // 4`.
3. **Torn-Line Repair Before Append (Implemented in `blast/core/memory.py`):** If a writer is killed (`SIGKILL`) mid-line, the file ends without a trailing `\n`. Before writing at EOF under `LOCK_EX`, `BlastEngine._write_locked()` inspects the final byte via `os.pread(fd, 1, size - 1)` and writes `"\n"` if missing. Thus `_iter_records()` skips *only* the torn line and never corrupts the next appended record.
4. **Zero External Daemons:** Blackboard and LTM state require no Redis, SQLite daemon, or external vector database.
5. **Reproducible 10k Latency — Scoped vs. Unscoped ([`benchmarks/ltm_eval.py`](benchmarks/ltm_eval.py)):** At 10,000 records (9,000 `MEMORY` + 1,000 `SUPERSEDE` = 8,000 active memories across 18 repos), measured on Apple Silicon with an in-process warmed `all-MiniLM-L6-v2` model:
   - **Scoped (`filter_repo="repo-0"`, `444` active docs):**
     - **Cold (no `_FoldCache`):** **`36.77 ms`** (1-clause) / **`37.51 ms`** (3-clause) (`33.53 ms` fold + `np.fromfile` + tokenize 444 docs + IDF build; `3.11–3.68 ms` warm encode; `0.12–0.29 ms` hybrid rank).
     - **Warm (with `_FoldCache`):** **`3.24 ms`** (1-clause) / **`3.97 ms`** (3-clause).
   - **Unscoped (`filter_repo=None`, all `8,000` active docs):**
     - **Cold (no `_FoldCache`):** **`54.23 ms`** (1-clause) / **`57.65 ms`** (3-clause) (`48.19 ms` fold + tokenize all 8,000 docs on M-series Mac, or `~64 ms` on slower CPUs — exceeding `50 ms` on cold cache miss).
     - **Warm (with `_FoldCache`):** **`6.04 ms`** (1-clause) / **`9.46 ms`** (3-clause).
   - **Cold Process vs. Warm Query Encode:** The first `SentenceTransformer.encode()` call in a brand-new process pays one-time PyTorch MPS/CPU kernel initialization (`~30–35 ms`, plus `~180 ms` weight load). `BlastServer` in [`blast/server.py`](blast/server.py) runs `embedder.encode(["warmup"])` in a background model-load thread at startup (`/embed` waits up to `MODEL_WAIT_SECS` meanwhile) so later requests pay the warm `3.1–4.7 ms` encode cost.
   - **Benchmark Execution Scope:** Note that `benchmarks/ltm_eval.py` is an offline synthetic calibration benchmark that imports tokenization and scoring primitives from `blast.core` to measure dataset accuracy and threshold margins; it operates directly on synthetic vectors and test arrays rather than exercising the full `BlastEngine` file-locking runtime. Runtime correctness, crash recovery, and multi-process concurrency invariants are verified by the pytest test suite in `tests/`.

---

## 9. Summary & Revision History

| Revision | Date | Author | Description |
|---|---|---|---|
| **1.0** | 2026-10-15 | BLAST Team | First revision: Budget-bounded blackboard architecture, JSONL schemas, and lifecycle workflows. |
| **2.0** | 2026-10-15 | BLAST Team | Second revision: Single-agent turn loop, mechanical hard-stop rules before decider judgment, additive fields (`turn`, `summary`, `refs`), checkpoint compaction, and unified `BlastEngine` API. |
| **3.0** | 2026-10-16 | BLAST Team | Third revision: Event-Log Long-Term Memory (LTM) subsystem (`events.jsonl` + `events.vecs.f32` + `MEMORY.md`), `MEMORY`/`SUPERSEDE` folding, write-time contextualization, and hybrid retrieval. |
| **3.1** | 2026-10-16 | BLAST Team | Post-peer-review revision (`t_d9bf7273` Turn 2): Fixed torn-line append corruption (M4) and validated `SUPERSEDE` state machine + 12-hex IDs (M6, S4) in `blast/core.py`; added `benchmarks/ltm_eval.py`. |
| **3.2** | 2026-10-16 | BLAST Team | Final peer-review closure (`t_d9bf7273` Turn 4, closing N1–N6): Restored $O(1)$ `push_event` without log fold (N5); added `deterministic_learning_id` + `exist_ok` recovery (N6); restricted `skip_exact` to exact normalized text (N2); dropped dense prefix after dev/held-out & scoped/unscoped evaluation proved raw `summary` + lexical `tags` achieves identical `0.9565` held-out F1 without cosine inflation (N3); documented both scoped (`36.8 ms` cold / `3.2 ms` warm) and unscoped (`54.2 ms` cold / `6.0 ms` warm) 10k latencies and marked constants provisional (N4). |
| **3.3** | 2026-10-17 | BLAST Team | Completed Event-Log LTM v1 subsystem implementation in `blast/core.py` (Topic B): `events.vecs.f32` binary vector sidecar, multi-clause BM25 IDF hybrid retrieval pipeline, deterministic `MEMORY.md` view renderer, `on_conflict` policies (`skip_exact`, `ignore`, `raise`), `find_similar_memories` dedup, and comprehensive test suite in `tests/test_ltm.py`. |
| **3.4** | 2026-10-17 | BLAST Team | Peer-review closure (Turn 4, closing R1–R5): Fixed cold-cache partial seeding (R1) and foreign-append masking (R2) via pre-write size verification; guarded duplicate supersedes (R3); made `complete_task` learnings rollback atomic on completion rejection without mutating caller output (R4); restored provisional status wording (R5). |
| **3.5** | 2026-10-18 | BLAST Team | Projects (§2.1, `blast/core/projects.py`): blackboard, task queue and `refs/` partitioned under `projects/<id>/` with explicit registration and flag → `$BLAST_PROJECT` → cwd resolution; LTM shared, with the project's `repo` / `repos` as default scope; project-seeded deterministic learning ids; `<project>:<ref>` cross-project refs; project-aware hooks, multi-project `blast-server`/dashboard; byte-preserving `blast project migrate`. |
| **3.6** | 2026-10-30 | BLAST Team | Removed the unused task queue (`tasks.jsonl`, `register_task` / `claim_task` / `complete_task`): agent runs already coordinate through `AGENT_STARTED` / `AGENT_FINISHED` on the board. `recover_learnings()` now replays the board only; `blast project migrate` no longer moves `tasks.jsonl`. |
| **3.7** | 2026-10-31 | BLAST Team | Renamed topics to tasks throughout: record key `task`, actions `DECLARE_TASK` / `RESOLVE_TASK` / `TAG_TASK` / `NUMBER_TASKS`, `declare_task` / `resolve_task` and friends, `TaskExistsError` / `TaskClosedError`, CLI `<task>` arguments, `$BLAST_TASK`, `/api/tasks/*`. Ids keep the `t` prefix. Old records are translated on read, never rewritten (§4). |
| **3.8** | 2026-10-31 | BLAST Team | No `decider` author: a DECIDER_CHECK and a RESOLVE_TASK are signed by the agent or person who wrote them (`--author`, else `$BLAST_AUTHOR`, else `agent`). Only `human` may extend a budget. |
| **3.9** | 2026-11-07 | BLAST Team | Messages and events (§4.1, `docs/design/board-messages-events.md`): every board record has `kind` `msg` (ids `tN.k`, no gaps) or `event` (ids `tN#k`); `entry_id` became `id`; `DECLARE_TASK` became the `TASK_CREATED` event and `TAG_TASK` / `EXTEND_BUDGET` the `TASK_UPDATED` event; `NUMBER_TASKS`, `b_` ids and the topic-era alias map are gone (no backward compatibility). |
