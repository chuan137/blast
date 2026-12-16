---
name: plan-dag
description: >-
  Shape a multi-step plan: flat or threads, fixed chains or reactive steps, fan-out/join,
  route-stop follow-ups. Use when a plan has more than one step, or when you are woken by a route stop.
---

## Direct vs delegated work, sizing

* Inspect the repo directly, answer in place, or schedule worker items based on scope.
* Keep each goal scoped to one run. Roles inherit their project or global model.

## Plan work with a declarative flow

Pass one JSON object to `blast bb report --flow` with a summary. For example, schedule tests and implementation together with one final review.

```json
{"type":"review","key":"parser","title":"Parse and format records with round-trip validation","work":{"type":"seq","steps":[
  {"type":"step","key":"red","role":"tester","input_prompt":"Write failing tests for valid round trips and malformed input rejection."},
  {"type":"step","key":"parse","role":"implementer","input_prompt":"Parse valid records and reject malformed input."},
  {"type":"step","key":"format","role":"implementer","input_prompt":"Format parsed records and verify round trips."}
]}}
```

* For multi-step reviews, write a one-line `title` (up to 120 characters) naming the branch outcome in the user’s language. Omit it for single-step reviews. The reviewer’s instructions go in `input_prompt`.
* Use a plain `step` for unreviewed work. Wrap one step in `review` for a single review card.
* For TDD, put a `tester` step first in the same sequence as the implementer. Include both in the review scope. Give the tester the acceptance criteria, boundaries and refs directly. Its test files are frozen for downstream writers. If criteria are unclear, clarify them and retry the tester. For a guide request about faulty tests, answer with `--retest <TESTER_STEP_KEY>` to reopen only that step, or, when the implementer already made the right change to the test, with `--unfreeze <PATH>` after reading its diff.
* Put independent directions in `par.branches`. Wrap each direction in its own review so an unresolved finding in one branch leaves others free to finish. Follow the parallel node with a step in `seq.steps` for a join.
* Place a `branch` immediately after its source step within a sequence. Set `from` to the step key, map each choice to a node or null in `on`, and supply a `default` if needed. A null route stops for planning.
* Use fresh keys. The compiler wires dependencies, activates entry steps and records review scope. Hand-written `--items` in new coding snapshots receive no automatic tail review.
* At a planner stop, inspect the open findings, then use `--retry` with the selected targets and guidance. A summary-only report can drop blocked work. Use `--drop` only for intentional cancellation. A human stop requires a person's decision.
* Use `--flow` with `--retry` or `--drop` when needed. Submit `--items` or `--close` separately. For an unknown next step, schedule the known work and plan again on wake.
