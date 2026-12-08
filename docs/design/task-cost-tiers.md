# Task-level cost tier: spec

**[PARTIAL]**（支持显式选择档位，失败后自动升级或提示升级、按目标自动分类仍属规划。）

代码依据：[blast/core/settings.py](../../blast/core/settings.py) · [blast/core/fleet.py](../../blast/core/fleet.py) · [blast/cli/parser.py](../../blast/cli/parser.py)。

## Field

**[DONE]**

- `tier` is a write-time preset accepted by the CLI. `expand_tier` resolves it against the fleet and stores `director` and `models` in the task settings. `tier` itself is absent from `SETTINGS_FIELDS`.

## Presets (data, not new runtime logic)

**[DONE]**

Each tier expands to the *existing* settings fields at write time. No new scheduler/harness
code should need to read `tier` directly.

- **trivial**: `director=none` (no planner item; a person or one-shot drives it), `models=
  {implementer: sonnet}`. The preset only selects director and models. Creating an item and enabling its review field are separate decisions.
- **standard**: `director=planner`, `models={}` (today's role defaults: planner=opus,
  explorer/implementer=sonnet, reviewer=opus) — unchanged from current behavior.
- **complex**: `director=planner`, `models={explorer: opus}` (escalate explorer above the
  sonnet default; planner/reviewer stay opus).

## CLI surface

**[DONE]**

- `blast set <TASK> --tier <trivial|standard|complex>`: sugar that writes the expanded fields
  in one call, mirroring how `--director` is set today.
- `blast bb declare ... --tier <...>`: start a task on a tier instead of setting it after the
  fact.

## Scope for this step (Step 1 — t87)

**[PARTIAL]**（可手动指定，自动分类待实施。）

- Manual only: no automatic classification of which tier a task should get. A person or the
  planner picks the tier explicitly.
- Auto-classification from goal text is Step 2 (see `t88`), deferred until this step
  produces enough cost/escalation data to calibrate against.

## Escalation path (planner ROLE.md documentation)

**[TODO]**

A proposed planner instruction would raise a failed trivial task to standard before retry. The current fleet prompt contains no such rule. A person can change the tier explicitly with `blast set TASK --tier standard`.

## Constraints

**[DONE]**

- Zero behavior change for any task that never sets `--tier`: absent tier must resolve to
  exactly today's settings (`director=planner`, `models={}`).
- `tier` is purely sugar over existing settings fields (`director`, `models`); expand it at
  write time, don't add new logic that interprets `tier` downstream.
- Validate `tier` the same way `director` is validated (settings.py's existing check
  pattern); reject unknown values with a clear error, not a silent fallback.

## Model selection at dispatch

**[DONE]**

At dispatch, the scheduler reads the task's model override for the role before falling back to project settings. See `blast/harness/scheduler.py`.
