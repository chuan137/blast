---
name: prove-it-works
description: >-
  Verify changed behavior end-to-end against the real runtime before reporting
  completion. Use before `blast bb report` on any implementation that changes
  user-visible behavior, CLI commands, API endpoints, state transitions, or UI.
---

## Scope and Trigger

* **When to apply**: Run after implementing code changes and before final `blast bb report` whenever behavior, interfaces, state machines, or UI changed.
* **Behavior over green mocks**: Compilation, type checks, and heavily mocked unit tests are necessary but insufficient. **NEVER** claim a feature or fix works without exercising the real execution path.

## Verification Workflow

* **Derive checks from acceptance criteria**: Map every item `Goal` and `Constraint` to a concrete observable check (CLI invocation, HTTP request/response, state transition, or rendered UI state).
* **Run the real path**: Execute the actual changed entrypoint against a realistic isolated fixture or temp state (never touching user production data such as `~/.blast`).
  * For bug fixes: reproduce the failure mode (or verify the exact failing input) and confirm the fixed code produces the expected output.
  * For state/UI/API changes: verify both the populated path and empty/error edge cases.
* **Prefer permanent tests, allow temporary scripts**: Add targeted automated tests to the test suite when appropriate; if an ad-hoc verification script is needed, run it from `/tmp` so no scratch files leak into the working-tree diff.
* **Re-run after final edit**: While developing, run targeted tests only. Then run any end-to-end check and the final-tree verification below on the exact final tree. **NEVER** cite test output from before your last edit.
  * **Light verification**: a diff that touches only `*.md` files or files under `tests/` skips the full suite: on the final tree, the related targeted tests pass, recorded with `blast bb test run --cmd`.
  * **Full verification**: any other diff, including a mixed one (`*.md` plus production code), runs the full suite once, on the final tree. Production code, `*.yaml`, and shared infrastructure (core modules, shared fixtures such as `tests/conftest.py`, config) are never exempt.
  * Run that full suite as one `blast bb test run` (no plain full run before it), unless your constraints leave it to a later step. Decide light or full from the diff first. Only for a full-suite diff does a change to shared infrastructure, or with unclear covering tests, skip the targeted phase and go straight to that one final-tree run.

## Failure Handling

* **Discrepancy or failure**: Fix the root cause and re-verify from scratch; **NEVER** loosen assertions, skip failing tests, or rationalize a mismatch as "pre-existing" without proof.
* **Unverifiable surface**: If an environment limit prevents running an end-to-end check (e.g., missing browser or external service), state explicitly what was **Verified** vs **Not verified** and why; **NEVER** present unrun behavior as verified.

## Output

* **Clean tree**: Confirm no temporary verification scripts or scratch artifacts remain in the working tree before reporting.
* **Concrete evidence**: Include the exact commands run, observed outputs/status codes, and pass/fail counts in `tests` / `notes` (via `blast bb test run` for suite evidence).
