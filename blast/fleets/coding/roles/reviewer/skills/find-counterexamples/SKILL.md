---
name: find-counterexamples
description: >-
  Review a behavior change or proposed fix by tracing plausible inputs and
  failure sequences through the recorded diff and surrounding code.
---

Start with the expected observable outcome. Pick a realistic case most likely
to break it. Work read-only from the supplied diffs and source. Do not run tests.

Choose a question that fits the change.

* For input handling, where do absent, empty, zero or repeated values take
  different branches? Which of those values can actually reach the branch?
* For persistent state, what survives an interruption between two effects?
  Trace a retry or a second writer only if the caller permits one.
* For changed interfaces, follow an existing caller through the new return
  value or error path to the user-visible result.

Try to disprove the failure. Check caller validation, transaction boundaries,
uniqueness constraints and other relevant guards. Compare the old and new
paths to distinguish a regression from an unrelated existing issue.

For example, after a write succeeds and its acknowledgement is lost, trace
whether the caller retries with the same key. If storage enforces uniqueness,
discard the duplicate-write hypothesis. Check how the caller handles the
conflict if the contract promises a successful retry.

Keep only reachable failures with a concrete consequence. For a re-review,
trace the original trigger through the fix and check affected neighboring
paths. A hypothetical risk alone cannot justify failure.
