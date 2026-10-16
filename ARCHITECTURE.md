# BLAST Architecture Document

**Document Version:** 3.0 (Third Revision)  
**Status:** Accepted / Active  
**Date:** 2026-10-16  
**Topic:** Single-Agent Turn Loop, Budget-Bounded Blackboard & Event-Log Long-Term Memory (LTM)  

---

## 1. Executive Summary

BLAST is a lightweight, file-backed shared memory and task queue designed for agent workflows. All persistent state resides in `$BLAST_HOME` (default: `~/.blast`) using append-only files synchronized via POSIX file locking (`fcntl.flock`).

This document defines the architecture of the **Blackboard Subsystem** (`blackboard.jsonl`, working memory) and the **Long-Term Memory (LTM) Subsystem** (`events.jsonl` + `events.vecs.f32` + `MEMORY.md`, distilled semantic/episodic knowledge):

1. **Immutable Board & Event Log:** All records are append-only; current state (active ideas, derived memory status) is reconstructed by folding the log.
2. **Autonomous Turns:** In each discrete turn or empirical spike, the agent reads current board context and decides *for itself* what action to take (hypothesize, benchmark, critique).
3. **Dual-Layered Decider:** Every turn terminates with an explicit Decider evaluation. Deterministic hard-stop rules (budget exhaustion, stalled findings, target answered) run *before* any LLM judgment. The Decider logs its verdict and remaining budget directly to the board.
4. **Bounded Context Growth:** Additive fields (`turn`, `summary`, `refs`) enable checkpoint compaction. A turn reads only the latest summary plus subsequent entries, keeping prompt context bounded ($O(1)$) while preserving the complete raw log for auditability and model fine-tuning.
5. **Event-Log LTM with Binary Vector Sidecar & Hybrid Retrieval:** Distilled learnings from resolved topics and completed tasks are consolidated into a slim append-only `events.jsonl` (`MEMORY` and `SUPERSEDE` records), backed by an append-only `float32` binary sidecar (`events.vecs.f32`) and a deterministically generated `MEMORY.md` view. Queries combine write-time contextual embeddings, multi-clause max-pooling, and code-aware BM25 IDF coverage to achieve `< 50 ms` retrieval at 10,000 memories without external daemons.
6. **Deferred Concurrency:** Full distributed claims and leases are deferred to `tasks.jsonl`. Deliberation runs sequentially (1 agent, at most 2 later), using first-class `author` tags to coordinate effortlessly without lock contention.

---

## 2. The BLAST System Triad

BLAST consists of three complementary components that form a closed coordination loop:

```
┌─────────────────────────────────────────────────────────────┐
│ 1. Blackboard (blackboard.jsonl)                           │
│    Sequential deliberation, hypotheses, spikes & decisions │
└──────────────┬──────────────────────────────▲───────────────┘
               │ (Spikes & Implementation)     │ (Empirical facts & constraints)
               ▼                               │
┌──────────────────────────────┐ ┌─────────────┴──────────────┐
│ 2. Task Queue (tasks.jsonl)  │ │ 3. Events (events.jsonl)   │
│    Atomic task claims (flock)│ │    Dense sentence-vector   │
│    Leases, DAG dependencies  │ │    semantic memory log     │
└──────────────────────────────┘ └────────────────────────────┘
```

1. **Blackboard (`blackboard.jsonl`)**: Shared conceptual whiteboard for exploring ambiguous topics, proposing ideas, running empirical spikes, and recording decisions across turns.
2. **Tasks (`tasks.jsonl`)**: Append-only task log with atomic lease claims, parent-child dependency tracking, and execution outputs.
3. **Events (`events.jsonl`)**: Append-only log of observations with dense vector embeddings (`sentence-transformers`), metadata filtering, and cosine similarity search.

---

## 3. Core Philosophy: Budget-Bounded Turn Deliberation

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
                                    │ (Append record to blackboard.jsonl)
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
1. **Budget Exhausted:** If `turns_used >= budget_max_turns`, execution stops immediately. The highest-confidence candidate is committed or the topic is marked as budget-limited.
2. **Stagnation Guard:** If no new findings, score improvements, or distinct proposals occurred over the last $N$ turns (default: 2), execution stops.
3. **Target Answered:** If the agent explicitly flags the target problem as solved and all constraints are satisfied, exploration terminates early.

Only if all mechanical guards pass does an optional LLM decider evaluate whether an additional spike is genuinely justified. By default, the decider operates with a **negative continuation bias**: it stops unless a specific, high-uncertainty empirical question remains that fits within the remaining turn budget.

---

## 4. Blackboard State Machine & JSONL Schema

All blackboard operations append immutable JSON objects to `$BLAST_HOME/blackboard.jsonl`. Complete state is reconstructed by replaying the log sequentially.

### 4.1 First-Class Additive Fields

Every blackboard entry supports three additive fields:
* **`turn` (integer):** The 1-indexed turn number within the topic.
* **`summary` (string):** A concise, one-line gist of the entry. Used for bounded board reading and sentence-transformer retrieval without parsing full payloads.
* **`refs` (list of strings):** Explicit references to prior entry IDs (e.g., `["b_2e11c105"]`) or relative artifact file paths (e.g., `["refs/bench_results.md"]`) that this entry builds upon or supersedes.

### 4.2 Record Types & Schemas

#### `DECLARE_TOPIC`
Initializes a new exploration topic.

```json
{
  "entry_id": "b_topic_declare",
  "topic": "cache-eviction-policy",
  "action": "DECLARE_TOPIC",
  "author": "architect-agent",
  "title": "Select Cache Eviction Policy for Embedded Runtime",
  "target": "Choose an eviction strategy meeting strict memory and zero-C-extension constraints",
  "constraints": [
    "Max RSS memory 16MB",
    "Zero external C-extensions",
    "POSIX flock safe"
  ],
  "status": "EXPLORING",
  "budget_max_turns": 3,
  "turn": 1,
  "summary": "Declare topic for embedded cache policy with 3-turn budget.",
  "refs": [],
  "timestamp": 1792008000.0
}
```

#### `PROPOSE`
Proposes an architectural design, hypothesis, or policy.

```json
{
  "entry_id": "b_idea_01",
  "topic": "cache-eviction-policy",
  "action": "PROPOSE",
  "idea_id": "pure-python-lru",
  "parent_id": null,
  "author": "perf-agent",
  "title": "Pure-Python OrderedDict LRU with Periodic Compaction",
  "content": "Implement LRU using collections.OrderedDict. Enforce max size limit and trigger compaction every 1,000 writes.",
  "confidence": 0.85,
  "status": "PROPOSED",
  "turn": 1,
  "summary": "OrderedDict LRU with periodic compaction; zero C dependencies.",
  "refs": [],
  "metadata": {"memory_estimate_mb": 12.0},
  "timestamp": 1792008100.0
}
```

#### `SPIKE_RESULT`
Records empirical benchmark or test execution findings.

```json
{
  "entry_id": "b_spike_01",
  "topic": "cache-eviction-policy",
  "action": "SPIKE_RESULT",
  "idea_id": "pure-python-lru",
  "author": "benchmark-agent",
  "finding": "Workload of 100k items peaked at 11.8MB RSS and 48,000 ops/sec.",
  "confidence_delta": 0.08,
  "turn": 2,
  "summary": "Empirical spike verified 11.8MB RSS (<16MB constraint) at 48k ops/sec.",
  "refs": ["b_idea_01", "refs/lru_benchmark.py"],
  "data": {"peak_rss_mb": 11.8, "throughput": 48000},
  "timestamp": 1792008200.0
}
```

#### `CRITIQUE`
Applies peer or self-review to an active idea.

```json
{
  "entry_id": "b_crit_01",
  "topic": "cache-eviction-policy",
  "action": "CRITIQUE",
  "idea_id": "pure-python-lru",
  "author": "reviewer-agent",
  "critique_type": "ENDORSEMENT",
  "content": "Spike data proves compliance with the 16MB memory boundary.",
  "confidence_delta": 0.05,
  "turn": 2,
  "summary": "Endorsement: Memory constraint empirical test passed.",
  "refs": ["b_spike_01"],
  "timestamp": 1792008250.0
}
```

#### `DECIDER_CHECK`
Logs the deterministic or judged decision at the conclusion of each turn.

```json
{
  "entry_id": "b_decide_t1",
  "topic": "cache-eviction-policy",
  "action": "DECIDER_CHECK",
  "author": "decider",
  "verdict": "CONTINUE",
  "reason": "Idea proposed but empirical memory verification needed in Turn 2.",
  "turn": 1,
  "budget_remaining": 2,
  "summary": "Turn 1 Decider: CONTINUE. Awaiting Turn 2 memory spike.",
  "refs": ["b_idea_01"],
  "timestamp": 1792008300.0
}
```

#### `COMPACT_SUMMARY`
Collapses earlier turns into a single checkpoint to keep board reads bounded ($O(1)$ context).

```json
{
  "entry_id": "b_compact_01",
  "topic": "cache-eviction-policy",
  "action": "COMPACT_SUMMARY",
  "author": "cleaner-agent",
  "summary": "Turn 1-2 Summary: OrderedDict LRU verified at 11.8MB RSS; constraints satisfied.",
  "supersedes_refs": ["b_idea_01", "b_spike_01", "b_crit_01", "b_decide_t1"],
  "turn": 2,
  "timestamp": 1792008350.0
}
```

#### `RESOLVE_TOPIC`
Terminates topic deliberation and establishes the canonical solution.

```json
{
  "entry_id": "b_resolve_01",
  "topic": "cache-eviction-policy",
  "action": "RESOLVE_TOPIC",
  "author": "decider",
  "status": "RESOLVED",
  "chosen_idea_id": "pure-python-lru",
  "conclusion": "Adopt OrderedDict LRU with periodic compaction. Emit task into tasks.jsonl.",
  "turn": 2,
  "summary": "Topic cache-eviction-policy RESOLVED at Turn 2. Budget remaining: 1 turn.",
  "refs": ["b_idea_01", "b_spike_01"],
  "timestamp": 1792008400.0
}
```

---

## 5. Bounded Context Reads & Compaction

To ensure agents do not incur unbounded token costs as deliberation logs grow:

1. **Checkpointing:** An agent or cleaner can append a `COMPACT_SUMMARY` entry. The entry contains a condensed narrative and a list of `supersedes_refs`.
2. **Turn Read Resolution:** When `get_topic_turn_context(topic)` prepares the prompt context for Turn $t$:
   - It scans backwards for the most recent `COMPACT_SUMMARY` (or `DECLARE_TOPIC` if no compaction exists).
   - It loads that summary as the foundational baseline.
   - It appends only entries created *after* that compaction checkpoint.
3. **Full Audit Log Retained:** Older raw entries remain permanently on disk in `blackboard.jsonl` for offline auditability, debugging, and training data generation.

---

## 6. Long-Term Memory (LTM) Subsystem (`events.jsonl` + `events.vecs.f32` + `MEMORY.md`)

While `blackboard.jsonl` serves as **working memory** within a topic, the **Long-Term Memory (LTM)** subsystem preserves validated constraints, architectural decisions, and postmortem learnings across topics, tasks, and sessions.

### 6.1 Storage Layout & Derived State

To avoid the `545 ms` JSON float parsing bottleneck at 10,000 records while keeping the event log append-only and human-inspectable, LTM state is split across three files in `$BLAST_HOME`:

```
events.jsonl     (Slim append-only source of truth: MEMORY & SUPERSEDE records)
events.vecs.f32  (Append-only raw float32 vector sidecar indexed by vec_offset/vec_dim)
     │
     │  fold active memories per scope
     ▼
MEMORY.md        (Deterministically generated read-only view for agents & humans)
```

1. **`events.jsonl` (Source of Truth):**
   - Contains two v1 record types: `MEMORY` and `SUPERSEDE` (`VOTE` is deferred to v2).
   - Lifecycle status (`ACTIVE`, `SUPERSEDED`, `DEPRECATED`) is **never mutated in place**; it is derived by folding the log: a `MEMORY` is `ACTIVE` unless referenced as `old` by a subsequent `SUPERSEDE` record (`new != null` $\rightarrow$ `SUPERSEDED`; `new == null` $\rightarrow$ `DEPRECATED`).
   - Legacy records without a `"type"` field or with inline `"embedding"` arrays remain 100% backward-compatible.

   ```json
   {"id": "e_a1f10f0f", "type": "MEMORY", "category": "constraint", "summary": "RK3588 NPU DMA crashes unless tensor dims are multiples of 64 bytes.", "tags": ["neural accelerator", "memory alignment padding"], "workspace": "/ws/ind", "repo": "vision-driver", "task_id": "task-quantize", "provenance": {"topic": "t_09e46cde", "entry_id": "b_2cc28e39", "task_id": "task-quantize"}, "author": "worker-vision", "embed_model": "all-MiniLM-L6-v2", "vec_offset": 0, "vec_dim": 384, "payload": {}, "timestamp": 1792115800.0}
   {"id": "e_99b01c2d", "type": "SUPERSEDE", "old": "e_0696eced", "new": "e_77d23a10", "reason": "Default gRPC port migrated to 9443 in v2", "author": "worker-backend", "timestamp": 1792115900.0}
   ```

2. **`events.vecs.f32` (Append-Only Binary Vector Sidecar):**
   - Stores raw `float32` vectors. Each `MEMORY` record stores `"vec_offset"` (starting `float32` index: `file_bytes // 4`) and `"vec_dim"` (`len(vec)`), allowing models of different dimensions (e.g., 64-dim test fakes and 384-dim `all-MiniLM-L6-v2`) to coexist safely without row-stride misalignment.
   - Shrinks `events.jsonl` 23× at 10,000 records (`75.72 MB` $\rightarrow$ `3.30 MB`) and reduces cold 10k fold + search latency from **545.88 ms $\rightarrow$ 18.35 ms** (**5.23 ms** warm).

3. **`MEMORY.md` (Generated Read-Only View):**
   - Deterministically rendered from the active memory fold, grouped by `scope` (`repo` / `workspace`) and `category`, with one line per active memory and its `[e_xxxxxxxx]` ID.
   - Regenerated atomically via temp file + `os.replace()` after writes.

### 6.2 Write Path: Contextual Indexing & Mutation-Time Dedup

1. **Write-Time Contextualization (Zero-LLM):**
   - Before calling `embedder.encode()`, the engine formats the embedding input string with scope, category, and optional synonym/concept tags:
     $$\text{embed\_input} = \texttt{"[}\{repo \lor workspace \lor \texttt{"global"}\}\texttt{ | }\{category\}\texttt{] }\{summary\}\texttt{ (}\{tags\}\texttt{)"}$$
   - This bridges jargon and abstraction gaps (lifting zero-overlap semantic queries on `all-MiniLM-L6-v2` from `cos = 0.189` $\rightarrow$ `0.367` / `0.717` hybrid) with zero LLM calls.
2. **Write-Time Dedup / Supersede Candidate Check:**
   - Calibrated on `all-MiniLM-L6-v2`, active memories in the same scope are flagged as conflict/supersede candidates when:
     $$\text{cos}(v_{\text{new}}, v_{\text{active}}) \ge 0.72 \quad \lor \quad \big(\text{cos}(v_{\text{new}}, v_{\text{active}}) \ge 0.55 \;\land\; \text{Jaccard}(T_{\text{new}}, T_{\text{active}}) \ge 0.30\big)$$
   - Callers on `resolve_topic(..., learnings=[...])`, `complete_task(..., learnings=[...])`, or `push_event(..., supersedes=[...])` can atomically record a new `MEMORY` and `SUPERSEDE` old entries in a single lock acquisition.

### 6.3 Read Path: Multi-Clause, Code-Aware IDF Hybrid Retrieval

To eliminate the four failure modes of naive vector search (bare identifier blind spots, linear blend dilution, multi-clause averaging, and jargon mismatch), LTM read retrieval operates in two regimes without any LLM in the loop:

1. **Small Scope (`< 50` active memories when loading broad scope context):**
   - Injects the full scope section from `MEMORY.md` directly into Turn 1 context and logs the injected memory IDs in `DECLARE_TOPIC.refs`.
2. **Targeted Query / Large Scope (`>= 50` active memories):**
   - **Clause Decomposition:** Splits multi-goal queries (`target` / `constraints`) on `[.;\n]+` into clauses $C = \{c_1, \dots, c_m\}$ and batch-encodes them in one pass.
   - **Code-Aware Dual Tokenization & BM25 IDF:** Tokenizes both intact lowercased symbols (`sys_gettid`, `rk3588`) and split `snake_case` / `camelCase` / alphanumeric sub-tokens (`sys`, `gettid`, `rk`, `3588`), weighting each token $t$ across the $N$ active memories in scope by:
     $$\text{IDF}(t) = \log\left(1 + \frac{N - df(t) + 0.5}{df(t) + 0.5}\right), \qquad \text{idf\_cov}(c, d) = \frac{\sum_{t \in c \cap d} \text{IDF}(t)}{\sum_{t \in c} \text{IDF}(t)}$$
   - **Per-Clause Max-Pooling:** Computes $\text{cos}_{\max}(C, d) = \max_{c \in C} \text{cos}(c, d)$ and $\text{idf\_cov}_{\max}(C, d) = \max_{c \in C} \text{idf\_cov}(c, d)$.
   - **Disjunctive Gate & Non-Diluting Ranker:** Admits candidates satisfying:
     $$\text{cos}_{\max}(C, d) \ge 0.30 \quad \lor \quad \text{idf\_cov}_{\max}(C, d) \ge 0.40$$
     and ranks admitted memories by:
     $$\text{score}(C, d) = \text{cos}_{\max}(C, d) + 0.35 \cdot \text{idf\_cov}_{\max}(C, d)$$

---

## 7. Implementation Specification (`blast/core.py`)

Both Blackboard and Long-Term Memory capabilities integrate directly into `BlastEngine` in [`blast/core.py`](file:///Users/D067954/Claude/blast/blast/core.py) without requiring external modules or daemons:

```python
class BlastEngine:
    # --- Topic & Blackboard Methods ---

    def declare_topic(
        self,
        topic: str,
        title: str,
        target: str,
        constraints: Optional[List[str]] = None,
        budget_max_turns: int = 3,
        author: str = "agent",
    ) -> str:
        """Append DECLARE_TOPIC entry to blackboard.jsonl under flock."""

    def record_turn(
        self,
        topic: str,
        action: str,  # 'PROPOSE' | 'SPIKE_RESULT' | 'CRITIQUE'
        content: str,
        idea_id: Optional[str] = None,
        parent_id: Optional[str] = None,
        title: Optional[str] = None,
        confidence: Optional[float] = None,
        confidence_delta: float = 0.0,
        turn: Optional[int] = None,
        summary: Optional[str] = None,
        refs: Optional[List[str]] = None,
        metadata: Optional[Dict[str, Any]] = None,
        author: str = "agent",
    ) -> str:
        """Append an agent contribution for the current turn."""

    def decide_turn(
        self,
        topic: str,
        verdict: str,  # 'CONTINUE' | 'STOP'
        reason: str,
        turn: int,
        budget_remaining: int,
        summary: Optional[str] = None,
        refs: Optional[List[str]] = None,
        author: str = "decider",
    ) -> str:
        """Append DECIDER_CHECK entry recording end-of-turn judgment."""

    def compact_topic(
        self,
        topic: str,
        summary: str,
        supersedes_refs: List[str],
        turn: int,
        author: str = "agent",
    ) -> str:
        """Append COMPACT_SUMMARY collapsing prior entries into a checkpoint."""

    def resolve_topic(
        self,
        topic: str,
        conclusion: str,
        chosen_idea_id: Optional[str] = None,
        status: str = "RESOLVED",  # 'RESOLVED' | 'ABANDONED'
        turn: Optional[int] = None,
        learnings: Optional[List[Dict[str, Any]]] = None,
        author: str = "decider",
    ) -> str:
        """Append RESOLVE_TOPIC closing exploration and optionally consolidate learnings to LTM."""

    def get_blackboard_state(
        self,
        topic: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Replay blackboard.jsonl and return state dict (topics, ideas, confidence, turns, decisions)."""

    def get_topic_turn_context(
        self,
        topic: str,
    ) -> Dict[str, Any]:
        """Return bounded context for the next turn: latest summary checkpoint + subsequent entries."""

    # --- Long-Term Memory (LTM) & Event Log Methods ---

    def push_event(
        self,
        summary: str,
        category: str = "observation",
        author: str = "agent",
        workspace: Optional[str] = None,
        repo: Optional[str] = None,
        project_id: Optional[str] = None,
        session_id: Optional[str] = None,
        task_id: Optional[str] = None,
        topic: Optional[str] = None,
        entry_id: Optional[str] = None,
        tags: Optional[List[str]] = None,
        supersedes: Optional[List[str]] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Contextualize, embed, append MEMORY (and optional SUPERSEDE) to events.jsonl
        + events.vecs.f32 under flock, and atomically refresh MEMORY.md."""

    def supersede_event(
        self,
        old_id: str,
        new_id: Optional[str] = None,
        reason: str = "",
        author: str = "agent",
    ) -> str:
        """Append SUPERSEDE record retiring old_id (or deprecating it if new_id is None)."""

    def find_similar_memories(
        self,
        text: str,
        workspace: Optional[str] = None,
        repo: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Write-time dedup check: return active memories in scope meeting
        cos >= 0.72 or (cos >= 0.55 and jaccard >= 0.30)."""

    def query_events(
        self,
        query_text: str,
        top_k: int = 5,
        filter_workspace: Optional[str] = None,
        filter_repo: Optional[str] = None,
        filter_task_id: Optional[str] = None,
        filter_category: Optional[str] = None,
        active_only: bool = True,
    ) -> List[Dict[str, Any]]:
        """Multi-clause, code-aware IDF + cosine hybrid search over active memories."""

    def render_memory_view(self) -> str:
        """Fold active memories from events.jsonl and atomically write MEMORY.md."""
```

### 7.1 State Derivation Rules

When `get_blackboard_state()` replays `blackboard.jsonl`:
- **Current Turn:** Highest `turn` recorded on any record for the topic.
- **Effective Confidence:** $\text{initial\_confidence} + \sum \text{confidence\_delta}$ (clamped between $0.0$ and $1.0$).
- **Active Ideas:** Status is `PROPOSED` unless updated by a `DECIDE` or `RESOLVE_TOPIC` record.
- **Topic Status:** `EXPLORING` until a `RESOLVE_TOPIC` record appears.
- **Turns Remaining:** $\max(0, \text{budget\_max\_turns} - \text{current\_turn})$.

When LTM folds `events.jsonl`:
- **Active Memories:** Every `MEMORY` record starts as `ACTIVE`. Each `SUPERSEDE` record marks `old` as `SUPERSEDED` (when `new` is an event ID) or `DEPRECATED` (when `new` is `null`).
- **Vector Resolution:** If `"vec_offset"` and `"vec_dim"` are present, slice `events.vecs.f32[vec_offset : vec_offset + vec_dim]`; otherwise fallback to inline `"embedding"`.

---

## 8. Reliability, Concurrency & Crash Resilience

1. **Atomic File Locking:** All reads use `fcntl.flock(f, fcntl.LOCK_SH)`; all writes use `fcntl.flock(f, fcntl.LOCK_EX)` with immediate `flush()`.
2. **Crash-Safe Sidecar Ordering:** On `push_event()`, under `LOCK_EX` on `events.jsonl`:
   - Step 1: Append `float32` bytes to `events.vecs.f32` and `flush()`, capturing `vec_offset = tell() // 4`.
   - Step 2: Append the JSON record to `events.jsonl` and `flush()`.
   - Step 3: Write `MEMORY.md.tmp.{pid}` and atomically rename via `os.replace()`.
   - If a process crashes after Step 1 before Step 2, unreferenced floats at the tail of `events.vecs.f32` are harmlessly bypassed on subsequent writes.
3. **Partial-Write Resilience:** Replay loops use `_iter_records()`, gracefully logging and skipping incomplete JSONL lines or truncated sidecar slices caused by sudden process termination.
4. **Zero External Daemons:** Blackboard and LTM state require no Redis, SQLite daemon, or external vector database.
5. **High-Speed Replay & Search:** Folding 10,000 slim JSONL lines and running hybrid vector + IDF search takes **18.35 ms cold / 5.23 ms warm** (`< 40 ms` end-to-end with local CPU query embedding, `< 10 ms` with `blast-embed-server`).

---

## 9. Summary & Revision History

| Revision | Date | Author | Description |
|---|---|---|---|
| **1.0** | 2026-10-15 | BLAST Team | First revision: Budget-bounded blackboard architecture, JSONL schemas, and lifecycle workflows. |
| **2.0** | 2026-10-15 | BLAST Team | Second revision: Single-agent turn loop, mechanical hard-stop rules before decider judgment, additive fields (`turn`, `summary`, `refs`), checkpoint compaction, and unified `BlastEngine` API. |
| **3.0** | 2026-10-16 | BLAST Team | Third revision: Finalized Event-Log Long-Term Memory (LTM) subsystem (`events.jsonl` + `events.vecs.f32` + `MEMORY.md`), `MEMORY`/`SUPERSEDE` folding, write-time contextualization & calibrated `all-MiniLM-L6-v2` dedup, multi-clause code-aware BM25 IDF hybrid retrieval, and crash-safe sidecar write ordering. |
