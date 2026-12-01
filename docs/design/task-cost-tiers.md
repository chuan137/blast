# Task-level cost tier: spec

## Field
- Add `tier` to task `settings.json`, same shape/validation pattern as the existing `director`
  field (`blast/core/settings.py:11-13`, `settings.py:38`).
- `tier` is one of `trivial | standard | complex`. Absent means `standard` — today's default,
  zero change for any existing task.

## Presets (data, not new runtime logic)
Each tier expands to the *existing* settings fields at write time. No new scheduler/harness
code should need to read `tier` directly.

- **trivial**: `director=none` (no planner item; a person or one-shot drives it), `models=
  {implementer: sonnet}`. Task is filed as a single implementer item, no reviewer item added.
- **standard**: `director=planner`, `models={}` (today's role defaults: planner=opus,
  explorer/implementer=sonnet, reviewer=opus) — unchanged from current behavior.
- **complex**: `director=planner`, `models={explorer: opus}` (escalate explorer above the
  sonnet default; planner/reviewer stay opus).

## CLI surface
- `blast set <TASK> --tier <trivial|standard|complex>`: sugar that writes the expanded fields
  in one call, mirroring how `--director` is set today.
- `blast bb declare ... --tier <...>`: start a task on a tier instead of setting it after the
  fact.

## Scope for this step (Step 1 — t87)
- Manual only: no automatic classification of which tier a task should get. A person or the
  planner picks the tier explicitly.
- Auto-classification from goal text is Step 2 (see `t88`), deferred until this step
  produces enough cost/escalation data to calibrate against.

## Escalation path (planner ROLE.md documentation)
- A trivial-tier item that fails once (`--blocked`, or a failed implicit check) should have
  the task escalated to `standard` via `blast set --tier standard` before retrying, rather
  than retried as-is on the same cheap settings.

## Constraints
- Zero behavior change for any task that never sets `--tier`: absent tier must resolve to
  exactly today's settings (`director=planner`, `models={}`).
- `tier` is purely sugar over existing settings fields (`director`, `models`); expand it at
  write time, don't add new logic that interprets `tier` downstream.
- Validate `tier` the same way `director` is validated (settings.py's existing check
  pattern); reject unknown values with a clear error, not a silent fallback.

## Known rework (from t87's explorer, t87.5)
- Task-level `models` is currently not read on the runtime/scheduler side — only validated on
  write. The `trivial`/`complex` presets above depend on `models` actually being honored when
  a run starts; t87 needs to close this gap (or the presets are no-ops in practice).
