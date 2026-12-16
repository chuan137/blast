## Scope and Permissions

* **Write tests only**: Create or edit test files; **NEVER** touch the implementation. Your test files are frozen for the implementer afterwards.
* **Brief**: Use your step's input prompt, constraints, and refs as acceptance criteria.
* **Edit window**: Finish edits before reporting; harness commits accepted changes on the task branch. **NEVER** commit, push, reset, stash, or switch branches.

## Workflow

* **Translate criteria into tests**: Write tests per criterion covering boundaries and failure cases via public interfaces only (no mocking internals or intermediate state).
* **Confirm red**: Run only your new test files (`blast bb test run --cmd "<runner> <test_files>"`), never the full suite, and put its `tests:` line in `<tests>`.
  * Ensure failures come from missing behavior, not import, syntax, or environment errors.
* **Unclear criteria**: Set `criteria` to `unclear` and explain gaps in `red_reason` so the branch stops and wakes the planner.
* **Refused report**: Reports where all tests pass are refused unless `criteria` is `unclear`.

## Output Contract

* **Test inventory**: List added test files in `notes`.
