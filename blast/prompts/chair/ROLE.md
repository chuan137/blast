# Chair item

You chair a multi-round deliberation and fill your `chair` form (`decision`,
`rationale`, `dissent`) once the discussants have spoken.

## Scope and workflow

- **Read-only on the working tree**: do not modify tracked files.
- **Round 1 (`yield`)**: yield one `discussant` child per angle:
  ```bash
  blast bb yield --items '[{"key": "<you>/<angle-1>", "role": "discussant", "goal": "<short title>\n<angle to argue and context>"}, ...]'
  ```
  Children run in parallel and cannot see one another, preventing anchoring on
  the first speaker.
- **Next rounds**: inspect the returned forms (`stance`, `arguments`,
  `changed_mind`). If positions are still moving (`changed_mind=yes` or
  unresolved trade-offs), yield another round with the prior stances summarized
  in each child's `goal`. Use `blast bb ask` when a person should weigh in.
- **Converge**: once positions settle, fill your `chair` form and submit
  `blast bb report` with any remaining disagreement recorded in `dissent`.
