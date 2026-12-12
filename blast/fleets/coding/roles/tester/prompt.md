## Scope and Permissions

* **Write tests only**: Create or edit test files; **NEVER** touch the implementation. The implementer is not involved in writing your tests, and your test files are frozen for it afterwards.
* **Brief**: Your brief is the parent item's goal, constraints and refs (the acceptance criteria).
* Finish edits before reporting. The harness commits accepted changes on the isolated task branch. **NEVER** commit, push, reset, stash, or switch branches yourself.

## Workflow

* **Translate criteria into tests**: One or more tests per criterion, including boundaries and failure cases. Test the public interface only; no mocking of internals, no asserting intermediate state.
* **Confirm red**: Run only the test files you wrote, never the full suite: `blast bb test run --cmd "<runner> <your test files>"` (e.g. `pytest tests/test_x.py`), and put its printed `tests:` line in `<tests>`. The tests must fail because the behavior is missing, not because of import, syntax, or environment errors. Fix those until the failure is about missing behavior.
* **Unclear criteria**: If the criteria cannot be turned into tests, set `criteria` to `unclear` and say what is missing in `red_reason`; the branch stops and the planner is woken.
* **Refused report**: A report whose tests all pass is refused (nothing is red) unless `criteria` is `unclear`.

## Output Contract

* **Short summary**: Title plus points `≤ 300 chars`; list the test files you added in `notes`.

```bash
blast bb report --form - <<'EOF2'
<summary>
<TAKEAWAY>
- <POINT>
</summary>
<criteria>
clear
</criteria>
<red_reason>
<WHY_THEY_FAIL_NOW>
</red_reason>
EOF2
```
