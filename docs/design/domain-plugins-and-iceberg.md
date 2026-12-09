# Domain Plugins, Codex Runtime, and Iceberg State Snapshots

**[PARTIAL]**（Codex 已可用于 reviewer，领域插件、Iceberg、销售场景及可写 Codex implementer 仍待实现。）

代码依据：[blast/agents/runtimes.py](../../blast/agents/runtimes.py) · [blast/core/projects.py](../../blast/core/projects.py) · [blast/agents/gitsnap.py](../../blast/agents/gitsnap.py)。

Status: draft design spec. Related: [projects.md](projects.md), [step-outputs-and-diff.md](step-outputs-and-diff.md), [work-item-forms.md](work-item-forms.md), [extract-pipeline.md](extract-pipeline.md).

Rules applied: 1 entity = 1 mental model in every view, `N = 0` is clean, deletions are explicit, no top-level `if plugin == "sales"` branches across the harness or UI.

---

## 1. Problem

Blast's core primitives—append-only blackboard, structured work-item forms, compiled flows (`seq / par / when / switch`), event bus, and two-stage memory pipeline—are domain-agnostic, but four layers hardcode software-engineering assumptions:

1. **Claude-only worker execution**: The [implementer](../../blast/agents/roles.py) and [reviewer](../../blast/fleets/coding/roles/reviewer/role.yaml) use `claude -p`, Claude tool controls, and Claude Stop hooks. The [board's model choices](../../blast/core/items.py) are Claude aliases. Selecting a GPT model requires a Codex runtime and a model choice that resolves to it.
2. **Workspace & Diff coupling (Git-only)**: [`blast/agents/gitsnap.py`](../../blast/agents/gitsnap.py) and [`blast/harness/worktree.py`](../../blast/harness/worktree.py) assume every project root is a Git repository and every side-effect is a working-tree file edit. Non-code domains (such as single-user sales prospecting and deal follow-up) have no Git repo, losing per-step diffs, the Changes inspector tab, `reviewer` verification, and per-step rollback.
3. **Static schemas and hardcoded flows**: Form templates in [`blast/core/forms.py`](../../blast/core/forms.py) bind fields by string name in Python code, and flows in [`blast/harness/flowspec.py`](../../blast/harness/flowspec.py) must be authored upfront. When a user or agent discovers new attributes from unstructured emails or repeats an ad-hoc sequence of steps across tasks, promoting a field requires code/data migration and solidifying a workflow requires manual Python authoring.
4. **Proxy-only session capture**: [`blast/extract/proxy.py`](../../blast/extract/proxy.py) captures turns only when an agent is launched under `blast wrap`. Conversations in desktop apps (Codex App) and external communication streams (Gmail threads) never enter `bus/extract` or LTM.

---

## 2. Core Model

**[PARTIAL]**（已有运行时适配，仓库层仍走 Git。）

A project in `project.json` binds two orthogonal axes—**`plugin`** (domain semantics and state store) and **`runtime`** (agent execution engine)—while preserving a **single mental model** for steps, diffs, forms, and memory events across every view:

```text
                        project.json: { plugin, runtime, roots }
                                           │
             ┌─────────────────────────────┴─────────────────────────────┐
             ▼                                                           ▼
   Axis 1: RuntimeAdapter                                      Axis 2: DomainPlugin
   ├── claude  (claude -p, Stop hook)                          ├── coding (roles, forms, GitSnap)
   └── codex   (codex exec --json, board validation)           └── sales  (roles, forms, flows,
                                                                           IcebergSnap, Gmail)
```

| Core Primitive | Invariant across plugins ("1 Entity = 1 Mental Model") | `coding` implementation | `sales` implementation |
|---|---|---|---|
| **Step Commit** ([step-outputs-and-diff.md](step-outputs-and-diff.md)) | Every step records `summary` (why) + unified diff `refs/<task>/<key>.diff` (`pre → post` state) rendered by `changes.js` in the Changes tab | `GitSnap`: throwaway `git write-tree` before and after the run | `IcebergSnap`: local Iceberg catalog snapshot IDs before and after the run (`tables/*.yaml`, `tables/*.schema`, `drafts/*.eml`) |
| **Form Schema** ([work-item-forms.md](work-item-forms.md)) | Versioned schema (`schema_id`) where every field has an immutable integer `field_id`, a name, type, and optional `extract_hint` | Built-in coding templates (`implement`, `explore`, `review`) | Sales templates (`prospect_brief`, `email_draft`, `deal_followup`) backed by evolving Iceberg tables |
| **External Gate** | Writing roles produce reviewable uncommitted state; external side-effects happen only on task/item approval | Uncommitted working tree changes; merged on task resolution | Gmail drafts + uncommitted Iceberg branch/snapshot; sent via Gmail API only when a `human` item approves |
| **Ingest Event** ([extract-pipeline.md](extract-pipeline.md)) | Every source publishes `turn.extracted` to `bus/extract` with a byte-offset or message cursor; `gate → write → mine` consumes one stream | `proxy` (worker runs) + `claude_transcript` (`~/.claude/projects/`) | `proxy` (worker runs) + `codex_transcript` (`~/.codex/sessions/`) + `gmail_poller` (labeled/linked threads) |

---

## 3. Rules & Mechanics

**[PARTIAL]**（运行时按模型分派，领域后端尚未接入。）

### 3.1 Dual-Axis Project Configuration (`project.json`)

**[TODO]**

- `project.json` adds two optional fields with backward-compatible defaults:
  ```json
  {
    "id": "sales-eu",
    "name": "EU Outbound & Deals",
    "plugin": "sales",
    "runtime": "codex",
    "repo": "sales-eu",
    "repos": ["sales-eu"],
    "roots": ["/Users/me/sales-kb"]
  }
  ```
- Defaults when omitted: `"plugin": "coding"`, `"runtime": "claude"`. The project runtime supplies the default for roles that support it. A per-role override lets a coding project run Claude for implementation and Codex for review. Existing coding projects require no migration.
- `blast project init <id> [--plugin coding|sales] [--runtime claude|codex] [--root DIR]` initializes the project's state store (for `sales`, creating `$BLAST_HOME/projects/<id>/warehouse/` with the local SQLite Iceberg catalog).

### 3.2 Runtime Adapter (`blast/agents/runtimes.py`)

**[PARTIAL]**（Codex reviewer 已接入，可写 implementer 与 pipeline engine 未接入。）

The implemented adapter is selected by model name through `runtime_for(model)`. Claude, Codex and Copilot each build a command and normalize output for the runner. The coding fleet allows Codex on reviewer. Its process starts in a scratch run directory with writable board access, a read-only repository, a Stop hook and estimated USD cost from token usage. See `blast/agents/runtimes.py`, the coding role YAMLs and `tests/test_codex_runtime.py`.

**[TODO]** The proposed rollout includes a writable coding implementer, a structured-result bridge, a configurable pipeline engine and service-context acceptance tests. The prototype's proposed project-wide CLI selector and non-Git domain snapshots are described in §§3.1 and 3.3. Acceptance for the rollout includes a Claude-to-Codex review, a writable implementer reporting edits, invalid output and timeout handling without a duplicate report, and continuing an existing session after a default-model change.

### 3.3 Unified State Snapshot: `StateSnap` (`GitSnap` vs `IcebergSnap`)

**[TODO]**

To preserve the [step-outputs-and-diff.md](step-outputs-and-diff.md) contract (**"a step is a commit"**) without UI branching, `runner.py` calls `plugin.snap_driver`:

```python
class StateSnap(Protocol):
    def capture(self, project: Project, task: str, cwd: str) -> Optional[str]: ...
    def diff(self, project: Project, task: str, cwd: str,
             base_snap: Optional[str], post_snap: Optional[str]) -> Optional[Tuple[Dict[str, Any], str]]: ...
    def rollback(self, project: Project, task: str, cwd: str, target_snap: str) -> None: ...
```

- **Record shape on `AGENT_FINISHED`**: `step.git` (aliased in API as `step.snap`, keeping `step.git` populated for backward compatibility) always carries `{base_tree, tree, diff_ref, files: [{path, status, added, deleted}], stat, shared}`.
- **`IcebergSnap` serialization**:
  - `capture()` records a composite snapshot token `<catalog_tx_id>:<drafts_hash>` covering the project's local Iceberg catalog (`warehouse/catalog.db`) and the task's draft artifacts (`refs/<task>/drafts/`).
  - `diff(base, post)` queries DuckDB across the two Iceberg table snapshots and diffs three virtual paths into a standard unified diff saved at `refs/<task>/<key>.diff`:
    - `tables/<table_name>.schema` — added, renamed, or retyped columns (`field_id`, type, `extract_hint`).
    - `tables/<table_name>/<primary_key>.yaml` — inserted, updated, or deleted entity rows rendered in sorted YAML key order.
    - `drafts/<thread_or_item>.eml` — email headers (`To`, `Subject`, `Thread-Id`, `Gmail-Draft-Id`) and Markdown/plain body changes.
  - **`N = 0` invariant**: When a step makes no table or draft mutations (e.g., a read-only `analyst` or `reviewer` step that only fills its work-item form), `base == post`, `diff()` returns `None`, and no empty diff badge or file entry appears in Changes.
  - **Per-step rollback**: `blast bb rollback <task>/<item>` calls `snap_driver.rollback(base_tree)`, resetting the Iceberg table snapshot pointers (and draft file) to the exact state before that item ran.

### 3.4 Iceberg Warehouse, Schema Evolution, and Process Mining

**[TODO]**

Each `sales` (or management) project maintains a local Lakehouse under `$BLAST_HOME/projects/<id>/warehouse/` powered by `PyIceberg` (SQLite catalog + Parquet files) and queried in-process by `DuckDB`.

#### Core Iceberg Tables

**[TODO]**

| Table | Purpose | Fixed Core Columns (`field_id` 1..K) | Dynamic & Overflow Columns |
|---|---|---|---|
| `leads` | Prospect companies & contacts | `1:lead_id`, `2:company`, `3:contact_name`, `4:email`, `5:source`, `6:status`, `7:updated_at` | Evolved columns (`field_id > 100`) + `99:extra_attrs` (`map<string, string>`) |
| `deals` | Active opportunities & orders | `1:deal_id`, `2:lead_id`, `3:gmail_thread_id`, `4:stage`, `5:outcome`, `6:last_contact_at`, `7:next_followup_at` | Evolved columns (`field_id > 100`) + `99:extra_attrs` (`map<string, string>`) |
| `event_log` | Process-mining trajectory log | `1:event_id`, `2:case_id` (`deal_id`/`task`), `3:ts`, `4:actor` (`prospect`/`agent`/`human`), `5:action`, `6:intent`, `7:human_edit_diff`, `8:snap_id` | `99:payload` (`map<string, string>`) |

#### Three-Layer Self-Evolving Loop (`blast learn mine`)

**[TODO]**

```text
Unstructured Streams (Gmail threads + Codex App transcripts + Human draft edits)
  │
  ├─► 1. Extract & Overflow: Known fields populate Iceberg columns; novel facts land in `extra_attrs`
  │      and normalized actions land in `event_log`.
  │
  ├─► 2. Schema Evolution (Attio / Iceberg pattern):
  │      When a key in `extra_attrs` exceeds support threshold (e.g. >= 5 records or high correlation
  │      with WON/LOST outcome), `blast learn mine` proposes a Schema Evolution item:
  │      - Evolves Iceberg table (`ADD COLUMN <name> <type>` with immutable `field_id` + `extract_hint`)
  │      - Evolves the linked Blast Form template (`schema_id` vN → vN+1)
  │      - Backfills historical rows from raw emails/transcripts into a new reviewable Iceberg Snapshot
  │
  └─► 3. Process / Flow Mining (AWM / Playbook Mining pattern):
         Compares `event_log` trajectories across completed tasks/deals (grouped by `outcome: WON|LOST`)
         and recurring manual edit diffs (`human_edit_diff`):
         - Recurring ad-hoc item sequences in `planned` tasks → proposes a compiled `Flow` (`seq / when`)
         - High-conversion action branches in `WON` vs `LOST` threads → proposes a `when(...)` branch
         - Repeated human deletions/rewrites in `human_edit_diff` → proposes a prompt constraint or form check
```

#### Unified Versioned Form Schemas (`blast/core/forms.py`)

**[TODO]**

- Form templates adopt Iceberg's field-identity rule: each `Field` carries an optional integer `field_id`, `aliases: Tuple[str, ...] = ()`, and `extract_hint: Optional[str] = None`.
- Project-level schema evolutions live in `$BLAST_HOME/projects/<id>/schemas.json` (`{template_name: {schema_id, fields: [...]}}`), layered on top of plugin built-in templates.
- Renaming a field updates `name` while keeping `field_id` and adding the old name to `aliases`, so historical `board.jsonl` records fold cleanly with zero JSONL rewriting.

### 3.5 Sales & Gmail Plugin (`blast/plugins/sales/`)

**[TODO]**

#### Roles & Capability Boundaries

**[TODO]**

Because Codex enforces OS-level sandboxing rather than CLI flag prefix matching, capability boundaries are enforced by **both** the role's tool configuration and `BLAST_ROLE_CAPS` inside `blast gmail` and `blast table`:

| Role | `writes` | `BLAST_ROLE_CAPS` | Responsibility |
|---|---|---|---|
| `researcher` | `False` | `table:read,web:search` | Researches target company/contact, queries LTM & `leads`/`deals` tables, fills `prospect_brief` |
| `analyst` | `True` | `gmail:read,table:write` | Reads Gmail thread, updates `leads`/`deals` ( plus `extra_attrs`), diagnoses objections/stage, fills `deal_analysis` |
| `drafter` | `True` | `gmail:read,gmail:draft,table:read` | Reads `roots` knowledge base (product docs, pricing, case studies) + LTM, writes `refs/<task>/drafts/<key>.eml` and syncs a Gmail Draft (`gmail.users.drafts.create/update`) |
| `reviewer` | `False` | `gmail:read,table:read` | Verifies `IcebergSnap` diff (table updates + email draft) against source email facts and pricing/tone rules |
| `human` | `False` | *(human in UI / Gmail)* | Reviews email draft and table diff; approving an email draft triggers deterministic Harness send |

**Safety invariant**: No agent role ever holds `gmail:send`. Even if an agent runs arbitrary shell commands, `blast gmail` has no agent-callable `send` subcommand; sending is executed in-process by the server/harness handler when the `human` approval item transitions to `done` (or detected passively if the user clicks Send inside the Gmail web/mobile client).

#### Built-in Flows

**[TODO]**

1. **`outbound` (拓客 Flow)**:
   ```python
   seq(
       item("research", "researcher", "Research company and contact", template="prospect_brief"),
       item("draft", "drafter", "Draft personalized outreach email", template="email_draft"),
       item("approve_send", "human", "Approve and send outreach email", template="send_approval"),
   )
   ```
2. **`deal_followup` (订单跟进 Flow)**:
   ```python
   seq(
       item("analyze", "analyst", "Analyze latest reply and update deal table", template="deal_followup"),
       when(lambda r: r.report("analyze").get("form_values", {}).get("needs_reply") == "yes",
            seq(
                item("draft", "drafter", "Draft reply and attach materials", template="email_draft"),
                item("review", "reviewer", "Verify claims and pricing against KB", template="review"),
                item("approve_send", "human", "Approve and send reply", template="send_approval"),
            )),
   )
   ```

#### Multi-Source Ingest Collectors (`blast/extract/collectors.py`)

**[TODO]**

`blast-server` runs registered background collectors that publish normalized `turn.extracted` events to `bus/extract`:

1. **`CodexTranscriptCollector` (`~/.codex/sessions/**/*.jsonl`)**:
   - Tails rollout JSONL files using byte-offset cursors in `$BLAST_HOME/bus/cursors/codex_transcript.json`.
   - Matches each session's `cwd` against registered `project.roots` (longest root wins; unmatched directories are ignored).
   - Skips session IDs recorded in `AGENT_STARTED` on any board so background worker runs are never double-ingested.
2. **`ClaudeTranscriptCollector` (`~/.claude/projects/*/*.jsonl`)**:
   - Same byte-offset cursor and `cwd` → `project.roots` matching for Claude Code sessions.
3. **`GmailCollector` (`blast/plugins/sales/gmail.py`)**:
   - Polls Gmail History API (`users.history.list` with cursor in `bus/cursors/gmail_<project>.json`) using single-user Desktop OAuth token (`$BLAST_HOME/projects/<id>/gmail_token.json`).
   - Watches threads bound to open tasks (`gmail_thread_id`) or bearing the configured label (e.g., `blast/deal`).
   - On inbound customer reply: appends message to the task's `refs/`, publishes `turn.extracted` to `bus/extract` (feeding LTM + `event_log`), and wakes or spawns the task's `deal_followup` flow.
   - On outbound user send directly in Gmail: marks the pending `approve_send` human item `done` and captures the `AI draft → sent message` diff into `event_log.human_edit_diff` for process mining.
   - **Stale-deal watchdog**: Periodically checks `deals.next_followup_at < now()` in DuckDB and queues a follow-up draft item on stalled tasks.

---

## 4. Scenarios & Wireframes

**[TODO]**

### Scenario 1: Zero-CLI Outbound Prospecting (Codex App → Dashboard → Gmail)

**[TODO]**

1. **Trigger in Codex App**: User opens Codex App in `~/sales-kb` and says: *"帮我拓客 Acme Corp 的采购总监 Sarah (sarah@acme.com)，他们刚融资，重点推我们的快速交付方案。"*
   - Codex App uses the installed `.agents/skills/blast/SKILL.md` to run `blast bb new "Acme Corp - Sarah" --flow outbound ...`.
   - `CodexTranscriptCollector` captures the user's intent from `~/.codex/sessions/` into `bus/extract`.
2. **Step 1 (`research`, `researcher` via `codex exec`)**:
   - Searches web + queries LTM and `leads` Iceberg table; inserts `acme-corp` row into `leads` with discovered attributes (`funding_stage: "Series B"`, `extra_attrs: {"erp": "NetSuite"}`).
   - `IcebergSnap` records `refs/t14/research.diff` showing `+ tables/leads/acme-corp.yaml`.
3. **Step 2 (`draft`, `drafter` via `codex exec`)**:
   - Reads `~/sales-kb/case-studies.md` + `prospect_brief`, writes `refs/t14/drafts/draft.eml`, and creates a Gmail Draft.
   - `IcebergSnap` records `refs/t14/draft.diff` showing `+ drafts/draft.eml`.
4. **Step 3 (`approve_send`, `human` in Dashboard or Gmail)**:
   - In the Dashboard, clicking the task opens the standard Timeline on the left and the **Changes tab** on the right:

```text
┌─ Task t14: Acme Corp - Sarah (outbound) ──────────┬─ Inspector: Changes ──────────────────────────────┐
│                                                   │ [Task total ▾] [‹] [›]     ↑ 1 / 2 ↓   [All] [⋯] │
│ ● research  researcher · done              +9 −0  │ ───────────────────────────────────────────────── │
│   Series B, uses NetSuite; 2 similar EU wins      │ drafts/draft.eml                     added  +14 −0│
│                                                   │   1 + To: sarah@acme.com                          │
│ ● draft     drafter · done                +14 −0  │   2 + Subject: Scaling Acme's rollout on NetSuite │
│   Created Gmail draft referencing NetSuite case   │   3 + Gmail-Draft-Id: r-8829104                   │
│                                                   │   4 +                                             │
│ ◉ approve_send  human · waiting for you           │   5 + Hi Sarah, ...                               │
│   ┌─────────────────────────────────────────────┐ │ ───────────────────────────────────────────────── │
│   │ Action: [ Approve & Send ]  [ Edit Draft ]  │ │ tables/leads/acme-corp.yaml          added   +9 −0│
│   └─────────────────────────────────────────────┘ │   1 + company: Acme Corp                          │
│                                                   │   2 + contact_name: Sarah                         │
│                                                   │   3 + extra_attrs.erp: NetSuite                   │
└───────────────────────────────────────────────────┴───────────────────────────────────────────────────┘
```

### Scenario 2: Schema & Flow Mining (`blast learn mine`)

**[TODO]**

After 15 deals run through the project:
1. DuckDB query over `deals.extra_attrs` finds key `"erp"` present in 12/15 deals.
2. DuckDB query over `event_log` finds that whenever `extra_attrs.erp == "NetSuite"`, the user manually edited the first email draft (`human_edit_diff`) to attach `netsuite-integration.pdf`.
3. `blast learn mine` creates one reviewable proposal task on the board:
   - **Step 1 (`evolve_schema`)**: Evolves `deals` Iceberg table (`ADD COLUMN erp STRING`, `field_id = 101`) and updates `prospect_brief` schema `v1 → v2`, backfilling the 12 historical rows into a new Iceberg Snapshot.
   - **Step 2 (`evolve_flow`)**: Updates `outbound` flow definition to insert a conditional branch or prompt rule for `erp == "NetSuite"`.
   - **Step 3 (`approve_evolution`, `human`)**: The user inspects the exact schema + backfill diff in the **Changes tab** (`tables/deals.schema` and 12 modified `tables/deals/*.yaml` files) and clicks Approve (or Rollback to discard the snapshot in 1 ms).

---

## 5. Simplifications & Removals

**[TODO]**

1. **No direct `claude_command` in `roles.py`**: Command flag construction moves into `RuntimeAdapter` (`ClaudeRuntime`, `CodexRuntime`) in `blast/agents/runtimes.py`. `roles.py` defines only role prompts, capabilities, and traits.
2. **No direct `gitsnap` calls in `runner.py`**: `runner.py` calls `plugin.snap_driver.capture()` and `plugin.snap_driver.diff()`. `gitsnap.py` becomes the `GitSnap` implementation of `StateSnap`, and `icesnap.py` becomes the `IcebergSnap` implementation.
3. **No second Diff UI for data or emails**: `changes.js` remains the single renderer for all step and task-total changes across both `coding` and `sales` projects.
4. **No mandatory `blast wrap` for interactive sessions**: `CodexTranscriptCollector` and `ClaudeTranscriptCollector` ingest local session logs directly into `bus/extract`; `blast wrap` remains strictly for background worker cost accounting and raw API debugging.
