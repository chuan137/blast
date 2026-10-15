# BLAST Architecture Document

**Document Version:** 2.0 (Second Revision)  
**Status:** Accepted / Active  
**Date:** 2026-10-15  
**Topic:** Single-Agent Turn Loop, Budget-Bounded Deliberation & Blackboard Architecture  

---

## 1. Executive Summary

BLAST is a lightweight, file-backed shared memory and task queue designed for agent workflows. All persistent state resides in `$BLAST_HOME` (default: `~/.blast`) using append-only JSONL files synchronized via POSIX file locking (`fcntl.flock`).

This document defines the architecture of the **Blackboard Subsystem** (`blackboard.jsonl`). Modern multi-agent systems demonstrate that open-ended conversational pipelines ("chatty agents") suffer from context bloat, quadratic token overhead, and coordination deadlocks. BLAST avoids these pitfalls by adopting a **Sequential, Budget-Bounded Turn Loop on an Immutable Blackboard**:

1. **Immutable Board:** All records are append-only; state is derived by replaying history or reading compact summaries.
2. **Autonomous Turns:** In each discrete turn or empirical spike, the agent reads current board context and decides *for itself* what action to take (hypothesize, benchmark, critique).
3. **Dual-Layered Decider:** Every turn terminates with an explicit Decider evaluation. Deterministic hard-stop rules (budget exhaustion, stalled findings, target answered) run *before* any LLM judgment. The Decider logs its verdict and remaining budget directly to the board.
4. **Bounded Context Growth:** Additive fields (`turn`, `summary`, `refs`) enable checkpoint compaction. A turn reads only the latest summary plus subsequent entries, keeping prompt context bounded ($O(1)$) while preserving the complete raw log for auditability and model fine-tuning.
5. **Deferred Concurrency:** Full distributed claims and leases are deferred to `tasks.jsonl`. Deliberation runs sequentially (1 agent, at most 2 later), using first-class `author` tags to coordinate effortlessly without lock contention.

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

## 6. Implementation Specification (`blast/core.py`)

The blackboard capabilities integrate directly into `BlastEngine` in [`blast/core.py`](file:///Users/D067954/Claude/blast/blast/core.py) without requiring external modules or daemons:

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
        author: str = "decider",
    ) -> str:
        """Append RESOLVE_TOPIC closing exploration."""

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
```

### 6.1 State Derivation Rules

When `get_blackboard_state()` replays `blackboard.jsonl`:
- **Current Turn:** Highest `turn` recorded on any record for the topic.
- **Effective Confidence:** $\text{initial\_confidence} + \sum \text{confidence\_delta}$ (clamped between $0.0$ and $1.0$).
- **Active Ideas:** Status is `PROPOSED` unless updated by a `DECIDE` or `RESOLVE_TOPIC` record.
- **Topic Status:** `EXPLORING` until a `RESOLVE_TOPIC` record appears.
- **Turns Remaining:** $\max(0, \text{budget\_max\_turns} - \text{current\_turn})$.

---

## 7. Reliability, Concurrency & Crash Resilience

1. **Atomic File Locking:** All reads use `fcntl.flock(f, fcntl.LOCK_SH)`; all writes use `fcntl.flock(f, fcntl.LOCK_EX)` with immediate `flush()`.
2. **Partial-Write Resilience:** Replay loops use the existing `_iter_records()` generator, gracefully logging and skipping incomplete lines caused by sudden process termination.
3. **Zero External Daemons:** Blackboard state requires no Redis, SQLite daemon, or background process. Any process with POSIX filesystem access can collaborate safely.
4. **Sub-Millisecond Replay:** Replaying 10,000 JSONL lines in Python takes $< 15\text{ms}$. With checkpoint compaction, turn context extraction takes $< 1\text{ms}$.

---

## 8. Summary & Revision History

| Revision | Date | Author | Description |
|---|---|---|---|
| **1.0** | 2026-10-15 | BLAST Team | First revision: Budget-bounded blackboard architecture, JSONL schemas, and lifecycle workflows. |
| **2.0** | 2026-10-15 | BLAST Team | Second revision: Single-agent turn loop, mechanical hard-stop rules before decider judgment, additive fields (`turn`, `summary`, `refs`), checkpoint compaction, and unified `BlastEngine` API. |
