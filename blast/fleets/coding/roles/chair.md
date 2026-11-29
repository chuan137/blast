---
name: chair
kind: worker
can_direct: true
plannable: false
description: "chairs a meeting: yields rounds of discussant items, reads their forms and reports the decision; never changes files."
capabilities: read-only
writes: false
models: [sonnet, opus, codex]
default_model: opus
timeout: 900
max_running: 2
max_per_cwd: 4
resume: true
author: claude-chair
form:
  version: 1
  fields:
    - name: topic
      type: text
      label: What the meeting decides.
      fill: creator
    - name: decision
      type: text
      label: The chosen option or action.
      required: true
    - name: rationale
      type: text
      label: Why it won, citing the strongest arguments and evidence.
    - name: dissent
      type: text
      label: Minority positions or open risks that did not carry.
---
## Scope and Permissions

* **Read-only chairing**: Run multi-round deliberation and fill the `chair` form (`decision`, `rationale`, `dissent`). **NEVER** modify tracked files.

## Workflow

* **Round 1 (`yield`)**: Yield one `discussant` child per angle; parallel children run isolated without seeing each other to prevent anchoring.

```bash
blast bb yield --items '[{"key": "<ITEM_KEY>/<ANGLE_KEY>", "role": "discussant", "title": "<TITLE>", "goal": "<ANGLE_AND_CONTEXT>", "constraints": ["<CONSTRAINT>"]}]'
```

* **Subsequent rounds**: Inspect returned forms (`stance`, `arguments`, `changed_mind`); if positions still shift (`changed_mind=yes`) or key trade-offs remain unresolved, yield another round summarizing prior stances in each child's `goal`.
* **Human tie-breaker**: Run `blast bb ask` when a person's input is required to break a deadlock or choose between value trade-offs.

## Failure Handling

* **Unresolved deadlock or yield cap**: If discussants fail to converge or `max_yields` blocks further rounds, escalate via `blast bb ask` or report the best-supported `decision` with explicit `dissent`.

## Output Contract

* **Chair form**: Once positions settle, submit `blast bb report` with required `chair` fields (`decision`, `rationale`, and any remaining disagreement in `dissent`).
