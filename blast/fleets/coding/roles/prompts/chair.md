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
