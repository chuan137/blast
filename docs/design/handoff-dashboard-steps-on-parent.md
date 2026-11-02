# Handoff: Dashboard update for steps-on-parent

**Branch**: `steps-on-parent` (commit `9a55798`)  
**Date**: 2026-11-01  
**Scope**: `blast/static/dashboard.html` only (plus minimal server-side changes if any)

---

## What changed in the engine (already committed)

Steps no longer create child tasks. They are entries on the parent auto task:

| Old (child task) | New (parent entry) |
|---|---|
| `DECLARE_TASK` with `plan` link | `STEP_START` with `step`, `role`, `stage_index` |
| `REPORT` on the child task | `REPORT` with `step` field on the parent |
| `RESOLVE_TASK` RESOLVED on child | `BLOCKED` with `step` field on the parent |

`plan_status(parent)` now returns:
```json
{
  "stage_index": 0,
  "reported":  ["lru"],          // step ids with a REPORT entry
  "waiting":   ["compact"],      // started but not yet done (STEP_START, no REPORT/BLOCKED)
  "blocked":   [],               // have a BLOCKED entry
  "unstarted": [],               // no STEP_START yet
  "stage_done": false,
  "has_next_stage": true,
  "current_step": { "id": "compact", "role": "explorer", ... }
}
```

There are no child tasks at all for auto tasks. `TASKS_DATA` will contain only one task object for the parent.

---

## What the dashboard must change

### 1. `withPlanLink` (lines 1291–1300) — delete entirely

This function reads `DECLARE_TASK.plan` to backfill `.parent`, `.step`, `.role` onto a task object. There are no child tasks, so this is dead code. Remove it and all call sites.

### 2. `stepsOf(t)` (line 1305) — rewrite

Old: `TASKS_DATA.filter(x => x.parent === t.id)` — finds child tasks.  
New: scan `t.entries` for `STEP_START` records from the current plan, return their step specs from `PLAN.stages`.

```js
function stepsOf(task) {
  // returns [{id, role, title, ...step spec from PLAN}] for the current stage
  var plan = latestPlanDecision(task);   // the latest PLAN entry with decision='plan'
  if (!plan) return [];
  var si = currentStageIndex(task);      // from STEP_START entries or 'next' decisions
  return (plan.stages[si] || {steps:[]}).steps || [];
}
```

### 3. `stepState(kid)` (line 1344) — rewrite

Old: reads `kid.active_run`, `kid.status`, `hasReport(kid)` on a child task object.  
New: takes `(task, stepId)` and reads entries on the parent:

```js
function stepState(task, stepId) {
  var entries = task.entries || [];
  if (entries.find(e => e.action === 'REPORT' && e.step === stepId))   return 'reported';
  if (entries.find(e => e.action === 'BLOCKED' && e.step === stepId))  return 'blocked';
  if (entries.find(e => e.action === 'STEP_START' && e.step === stepId)) return 'running';
  return 'unstarted';
}
```

### 4. `renderPlanStages` (lines 1372–1428) — rewrite matching

Old: `kids.find(k => k.plan_entry === planEntry.entry_id && k.step === sp.id)` — finds a child task.  
New: derive state from parent entries directly, using `stepState(parent, sp.id)`.

### 5. `planBadge` (lines 1619–1642) — simplify

Old: `if (task.parent)` shows step info; else counts `stepsOf(task)`.  
New: there are no child tasks, so the `task.parent` branch goes away. Just count steps from the plan.

### 6. `planNext` (lines 1430–1458) — rewrite

Old: filters `stepsOf(task)` for child tasks that are `EXPLORING` and checks `hasReport`.  
New: read `plan_status`-equivalent from entries: count reported/waiting/unstarted step ids.

### 7. `taskRow` sidebar (lines 869–898) — simplify

Old: child tasks are rendered as indented rows under the parent (chevron, expand/collapse).  
New: no child rows. Remove the `kidsOf` grouping and the `step` variable that drives indented display. The parent's row can show a compact step summary inline (e.g. "2/3 steps done").

### 8. `renderPlanThread` / `agentItems` / `planGroup` (lines 1484–1616)

Old: `planGroup(task)` = `[task].concat(stepsOf(task))`; iterates child tasks for their entries.  
New: `planGroup(task)` = `[task]`. All entries live on the task. The `{src: step_child_task}` mechanism in `renderPlanThread` goes away; instead, use the `step` field on each entry to annotate messages.

### 9. `entryKind` (lines 1817–1887) — add new cases

Must handle the three new entry types:
```js
case 'STEP_START': return { label: '▶ ' + (entry.step || 'step'), ... };
case 'BLOCKED':    return { label: '✗ ' + (entry.step || 'step'), ... };
// REPORT already exists but now has a `step` field — show it
```

### 10. `renderMessage` (line 1923) — step badge

Old: `opts.step.id` is a child task id passed to `selectTask()`.  
New: there is no child task to navigate to. The step badge can still show the step name inline, but `selectTask()` can't point to it. Either drop the badge's click handler or point it to the parent with the step highlighted.

---

## What the server/CLI must expose (if needed)

`plan_status` already returns the new fields. The server's `GET /board` route feeds `TASKS_DATA`. Confirm it includes entries on the parent task (it should — the board replay gives full entries). No new routes needed.

---

## Suggested order

1. Delete `withPlanLink` and fix any JS error that causes (quick).
2. Rewrite `stepsOf` / `stepState` — most things depend on these.
3. Fix `renderPlanStages` to use the new state.
4. Fix `planNext`, `planBadge`, `taskRow`.
5. Add `STEP_START` / `BLOCKED` to `entryKind`.
6. Simplify `planGroup` / `agentItems` / `renderPlanThread`.

Test by resetting the demo (`scripts/reset_demo.sh`), running a planner cycle, and watching steps appear as entries rather than rows in the sidebar.

---

## Key invariants the dashboard must respect

- An auto task's `entries` array is the single source of truth for step state.
- The task's `runs` array shows AGENT_STARTED/FINISHED on the parent (one run per step, plus planner/manager runs).
- `STEP_START.step` + `REPORT.step` + `BLOCKED.step` match the `id` in `PLAN.stages[i].steps[j].id`.
- Stage index: from `STEP_START.stage_index` (highest seen), or from the last `PLAN(decision=next).stage` name → look up index in `PLAN.stages`.
- A step is "done" when it has a REPORT or BLOCKED entry. "Running" = has STEP_START but no REPORT/BLOCKED. "Unstarted" = no STEP_START at all.
