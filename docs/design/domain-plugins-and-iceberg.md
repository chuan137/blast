# Domain Plugins, Codex Runtime, and Iceberg State Snapshots

Status: draft design spec. Related: [projects.md](projects.md), [step-outputs-and-diff.md](step-outputs-and-diff.md), [work-item-forms.md](work-item-forms.md), [extract-pipeline.md](extract-pipeline.md).

Rules applied: 1 entity = 1 mental model in every view, `N = 0` is clean, deletions are explicit, no top-level `if plugin == "sales"` branches across the harness or UI.

---

## 1. Problem

Blast's core primitives—append-only blackboard, structured work-item forms, compiled flows (`seq / par / when / switch`), event bus, and two-stage memory pipeline—are domain-agnostic, but four layers hardcode software-engineering assumptions:

1. **Claude-only worker execution**: The [implementer](../../blast/agents/roles.py) and [reviewer](../../blast/fleets/coding/roles/reviewer.yaml) use `claude -p`, Claude tool controls, and Claude Stop hooks. The [board's model choices](../../blast/core/items.py) are Claude aliases. Selecting a GPT model requires a Codex runtime and a model choice that resolves to it.
2. **Workspace & Diff coupling (Git-only)**: [`blast/agents/gitsnap.py`](../../blast/agents/gitsnap.py) and [`blast/harness/worktree.py`](../../blast/harness/worktree.py) assume every project root is a Git repository and every side-effect is a working-tree file edit. Non-code domains (such as single-user sales prospecting and deal follow-up) have no Git repo, losing per-step diffs, the Changes inspector tab, `reviewer` verification, and per-step rollback.
3. **Static schemas and hardcoded flows**: Form templates in [`blast/core/forms.py`](../../blast/core/forms.py) bind fields by string name in Python code, and flows in [`blast/harness/flowspec.py`](../../blast/harness/flowspec.py) must be authored upfront. When a user or agent discovers new attributes from unstructured emails or repeats an ad-hoc sequence of steps across tasks, promoting a field requires code/data migration and solidifying a workflow requires manual Python authoring.
4. **Proxy-only session capture**: [`blast/extract/proxy.py`](../../blast/extract/proxy.py) captures turns only when an agent is launched under `blast wrap`. Conversations in desktop apps (Codex App) and external communication streams (Gmail threads) never enter `bus/extract` or LTM.

---

## 2. Core Model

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

### 3.1 Dual-Axis Project Configuration (`project.json`)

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

`RoleSpec` defines the role, prompt, and limits. The runtime adapter owns command construction and output parsing. The runner owns the process lifecycle, board validation, and snapshots.

| Mechanism | `ClaudeRuntime` | `CodexRuntime` |
|---|---|---|
| **Command** | `claude -p <prompt> --output-format json ...` | `codex exec --json -C <cwd> --sandbox <mode> <prompt>` |
| **Session resume** | `--resume <session_id>` | `codex exec resume --json <thread_id> <prompt>` (`thread_id` captured from `thread.started`) |
| **Non-Git roots** | Supported natively | Enabled via `--skip-git-repo-check` |
| **Board completion** | In-process Claude Stop hook (`hook-stop ROLE`) | Blast validates the structured final action and applies it to the assigned item. A successful exit requires a valid item action. |
| **Permission boundary** | `--allowed-tools` + `--permission-mode dontAsk` | `read-only` for reviewer and comment turns, `workspace-write` for implementer turns. Blast retains board write access and submits the worker's validated action. |
| **Cost & token accounting** | Parsed from final JSON `total_cost_usd`, fallback to `proxycost.py` | Record input, cached input, and output tokens from `turn.completed`. Keep USD cost unset when the runtime returns usage alone. |
| **Pipeline engine** | `claude:<model>` | `codex:<model>` (reuses local `~/.codex/` subscription login; no separate API key required) |

#### Coding worker rollout

The installed Codex CLI (`0.172.0`) exposes `codex exec`, `--json`, `--output-schema`, and `resume`. It has no global shell-tool allowlist equivalent to Claude's `--allowed-tools`. Codex's sandbox governs filesystem access, and MCP tools can be filtered per server. Keep approval prompts disabled for headless workers. [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) · [Codex configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference)

1. **Reviewer first.** Supply the assigned item's acceptance criteria and the upstream diff refs resolved by Blast. Run Codex with a read-only workspace and request a structured result with the existing review form fields, including `verdict` and `findings`. The runner validates the result and uses the existing board write path with the assigned task, item, and author. Keep `BLAST_HOME` outside the child's writable roots.
2. **Implementer.** Run in the assigned task working directory with `workspace-write`. Accept the existing report, question, and blocked actions through the runner. Reuse `GitSnap` for the item diff and the scheduler's one-writer limit. The work stays uncommitted for review.
3. **Resume and model selection.** Record the runtime and effective model with the run. Persist the Codex `thread_id` from `thread.started` and use it for same-runtime continuations. Treat historical runs without runtime metadata as Claude. A reply to an existing item resumes its original runtime even if the role default changes. A fresh turn can use the new default. Resolve model choices through one role/runtime catalog shared by settings, item validation, and dispatch.

The CLI resolves to `~/.local/bin/codex`, a directory on the [Blast launch agent PATH](../../scripts/com.blast.server.plist). `codex login status` reported ChatGPT login in the interactive shell. A service-context smoke test still needs to confirm that Blast can start the CLI, access the expected saved login, and complete a Codex turn.

Acceptance checks for the rollout:

- Run a Claude implementer item followed by a Codex review of its recorded diff. The review writes one result and creates no working-tree diff. The CLI and Dashboard show the same item outcome.
- Run a Codex implementer item and confirm the worktree edits, test results, recorded diff, and board report. Exercise question and blocked outcomes through the same item lifecycle.
- Exercise an invalid or missing structured result, a failed turn, and a timeout. Each keeps its existing failure or retry semantics, with no duplicate board write. Resume a Codex thread and an existing Claude session after changing a role default.

### 3.3 Unified State Snapshot: `StateSnap` (`GitSnap` vs `IcebergSnap`)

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

Each `sales` (or management) project maintains a local Lakehouse under `$BLAST_HOME/projects/<id>/warehouse/` powered by `PyIceberg` (SQLite catalog + Parquet files) and queried in-process by `DuckDB`.

#### Core Iceberg Tables

| Table | Purpose | Fixed Core Columns (`field_id` 1..K) | Dynamic & Overflow Columns |
|---|---|---|---|
| `leads` | Prospect companies & contacts | `1:lead_id`, `2:company`, `3:contact_name`, `4:email`, `5:source`, `6:status`, `7:updated_at` | Evolved columns (`field_id > 100`) + `99:extra_attrs` (`map<string, string>`) |
| `deals` | Active opportunities & orders | `1:deal_id`, `2:lead_id`, `3:gmail_thread_id`, `4:stage`, `5:outcome`, `6:last_contact_at`, `7:next_followup_at` | Evolved columns (`field_id > 100`) + `99:extra_attrs` (`map<string, string>`) |
| `event_log` | Process-mining trajectory log | `1:event_id`, `2:case_id` (`deal_id`/`task`), `3:ts`, `4:actor` (`prospect`/`agent`/`human`), `5:action`, `6:intent`, `7:human_edit_diff`, `8:snap_id` | `99:payload` (`map<string, string>`) |

#### Three-Layer Self-Evolving Loop (`blast learn mine`)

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

- Form templates adopt Iceberg's field-identity rule: each `Field` carries an optional integer `field_id`, `aliases: Tuple[str, ...] = ()`, and `extract_hint: Optional[str] = None`.
- Project-level schema evolutions live in `$BLAST_HOME/projects/<id>/schemas.json` (`{template_name: {schema_id, fields: [...]}}`), layered on top of plugin built-in templates.
- Renaming a field updates `name` while keeping `field_id` and adding the old name to `aliases`, so historical `board.jsonl` records fold cleanly with zero JSONL rewriting.

### 3.5 Sales & Gmail Plugin (`blast/plugins/sales/`)

#### Roles & Capability Boundaries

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

### Scenario 1: Zero-CLI Outbound Prospecting (Codex App → Dashboard → Gmail)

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

After 15 deals run through the project:
1. DuckDB query over `deals.extra_attrs` finds key `"erp"` present in 12/15 deals.
2. DuckDB query over `event_log` finds that whenever `extra_attrs.erp == "NetSuite"`, the user manually edited the first email draft (`human_edit_diff`) to attach `netsuite-integration.pdf`.
3. `blast learn mine` creates one reviewable proposal task on the board:
   - **Step 1 (`evolve_schema`)**: Evolves `deals` Iceberg table (`ADD COLUMN erp STRING`, `field_id = 101`) and updates `prospect_brief` schema `v1 → v2`, backfilling the 12 historical rows into a new Iceberg Snapshot.
   - **Step 2 (`evolve_flow`)**: Updates `outbound` flow definition to insert a conditional branch or prompt rule for `erp == "NetSuite"`.
   - **Step 3 (`approve_evolution`, `human`)**: The user inspects the exact schema + backfill diff in the **Changes tab** (`tables/deals.schema` and 12 modified `tables/deals/*.yaml` files) and clicks Approve (or Rollback to discard the snapshot in 1 ms).

---

## 5. Simplifications & Removals

1. **No direct `claude_command` in `roles.py`**: Command flag construction moves into `RuntimeAdapter` (`ClaudeRuntime`, `CodexRuntime`) in `blast/agents/runtimes.py`. `roles.py` defines only role prompts, capabilities, and traits.
2. **No direct `gitsnap` calls in `runner.py`**: `runner.py` calls `plugin.snap_driver.capture()` and `plugin.snap_driver.diff()`. `gitsnap.py` becomes the `GitSnap` implementation of `StateSnap`, and `icesnap.py` becomes the `IcebergSnap` implementation.
3. **No second Diff UI for data or emails**: `changes.js` remains the single renderer for all step and task-total changes across both `coding` and `sales` projects.
4. **No mandatory `blast wrap` for interactive sessions**: `CodexTranscriptCollector` and `ClaudeTranscriptCollector` ingest local session logs directly into `bus/extract`; `blast wrap` remains strictly for background worker cost accounting and raw API debugging.
