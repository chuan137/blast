---
name: why
description: >-
  Trace the history and rationale behind existing code, state, or constraints.
  Use when investigating why logic was written a certain way, whether an old
  workaround or invariant still holds, or what hidden contracts a change or
  deletion could break.
---

## Scope and Trigger

* **When to apply**: Run when a task asks why existing behavior exists, whether legacy logic can be removed/changed, or what historical constraints govern a module.
* **Read-only archaeology**: Inspect code, git history, board records, and LTM only. **NEVER** edit tracked files or speculate without citing historical evidence.

## Read Context

* **Start from the artifact**: Locate the exact symbol, branch, flag, or file (`Read`, `Grep`, `Glob`) before querying history.
* **Trace git lineage**: Use `git log -L`, `git log -S`, `git blame`, and `git show <SHA>` to find the introducing commit, later fixes, and reverts.
* **Check project memory and board**: Run `blast mem query` and inspect cited task/item refs (`blast bb show`, `blast bb ref`) to recover design rationale, incidents, and tradeoffs not visible in code comments.

## Archaeology Workflow

* **Reconstruct the original problem**: Identify the bug, constraint, or requirement the code originally solved; cite exact commit SHAs, `file:line`, and task/LTM refs.
* **Test whether the premise still holds**: Verify against the current codebase whether the original trigger, dependency, or limitation still exists today.
  * Label each premise **Still active**, **Obsolete**, or **Unverified** with current `file:line` evidence.
* **Map hidden contracts**: List implicit invariants, callers, tests, persisted data formats, or external assumptions that depend on the current behavior.
* **Distinguish intent from accident**: Separate deliberate invariants (explicitly tested or documented in commits/LTM) from incidental side effects or temporary workarounds.

## Failure Handling

* **Missing or shallow history**: If squash commits, missing PRs, or deleted docs obscure the original reason, state the exact gap and what remains **Unverified**. **NEVER** invent a rationale from variable names alone.
* **Conflicting evidence**: When code comments, LTM, and commit history disagree, quote each source with its date/commit and treat the live code and tests as runtime ground truth.

## Output

* **Three-part answer in `findings`**: Structure `findings` around:
  * **Origin**: Why it was written (commit/task/LTM evidence).
  * **Current validity**: Whether the original premise still holds today.
  * **Change risk**: Hidden contracts or invariants that modifying/removing it would affect, plus a concrete `recommendation` (`proceed` / `rework` / `stop`).
