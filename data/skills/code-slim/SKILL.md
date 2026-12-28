---
name: code-slim
description: Compress and structurally simplify a bloated source file (default target -50% lines) by reorganizing structure, removing dead code, unifying duplicate logic, and deduplicating across callers without sacrificing readability or shifting complexity to other files. Use when the user asks to slim down, compress, or holistically refactor an oversized module.
argument-hint: "<TARGET_FILE> [target reduction, default 50%]"
---

## Scope and Hard Rules

* **Target goal**: Reduce `<TARGET_FILE>` line count by the requested ratio (default `50%`) through genuine structural simplification and holistic codebase optimization.
* **No syntax golf**: **NEVER** sacrifice readability to save lines. **MUST NOT** use `;` statement chaining, lines over `120 chars`, cryptic nested ternaries, unreadable comprehensions, or dunder hacks (`__setitem__`, etc.).
* **No complexity shifting**: **NEVER** split `<TARGET_FILE>` into new helper modules or relocate its functions into sibling files just to shrink `<TARGET_FILE>`.
* **Holistic net reduction**: Edit callers and sibling files only when removing genuine cross-file duplication, dead exports, or redundant thin wrappers. Verify total repository diff (`git diff --stat`) is net negative in proportion to `<TARGET_FILE>`'s reduction.
* **Behavior preservation**: Retain 100% of observable behavior, error message contracts, and edge-case semantics unless the user explicitly approves dropping a feature or compatibility layer.

## Baseline and Audit

* **Measure baseline**: Record total lines, non-blank code lines, docstring/comment lines, and blank lines of `<TARGET_FILE>` before editing.
* **Map symbol usage**: Run an AST or import scan across production code and tests to classify every symbol in `<TARGET_FILE>` as dead (`0` callers), test-only, single-caller, or multi-caller.
* **Identify cross-file duplication**: Check sibling modules for hardcoded copies of a single source of truth (e.g., duplicate schemas, config tables, or thin pass-through wrappers) that can be deleted holistically.
* **Run baseline tests**: Execute the test suites covering `<TARGET_FILE>` and its callers before making any edits.

## Compression Workflow

* **Reorganize top-to-bottom**: Group `<TARGET_FILE>` into clear, cohesive sections (`# -- Section --`) ordered from constants/types → primitives → core logic → high-level orchestration.
* **Delete dead and redundant surface**:
  * Remove unused constants, dead helpers, unused `__all__`, and single-purpose pass-through wrappers.
  * Replace hardcoded duplicates with direct reads from the canonical source of truth and update affected callers and tests.
* **Unify repeated algorithms**:
  * Merge duplicate scans, reverse lookups, recursive tree walkers, fixpoint loops, and payload builders into single clean parameterized helpers.
  * Convert repetitive `if/raise` guard ladders into clear declarative rule tables while preserving exact error messages and evaluation order.
  * Reuse single-pass projections/snapshots across loops instead of recomputing state repeatedly.
* **Consolidate boilerplate**:
  * Replace repetitive field-by-field serialization or `None`-clearing chains with standard dict updates or field-name loops.
  * Combine consecutive `try/except` blocks that normalize the same error type.
  * Condense multi-paragraph essay docstrings to crisp `1–2 line` contract summaries; omit docstrings on self-explanatory `1–2 line` predicates.
* **Check readability after each pass**: Read the full edited file to catch and replace any non-idiomatic shortcuts before running final tests.

## Failure and Stop Conditions

* **Honest readability floor**: When remaining lines are irreducible domain logic and further reduction would require syntax golf, complexity shifting, or breaking public contracts, **STOP** immediately.
* **Escalate architectural trade-offs**: Present the measured floor (total lines and non-blank code lines) and list `2–3` concrete architectural options (e.g., unifying dual data representations across callers, removing legacy compatibility paths, or simplifying feature scope) for user decision.
* **Test regressions**: **NEVER** weaken or delete behavioral assertions to make tests pass; update test imports/calls only when a redundant wrapper or duplicate type was intentionally removed.

## Verification and Output

* **Verify imports and diff**: Run the verification checks after the final edit:

```bash
wc -l <TARGET_FILE>
git diff --stat
```

* **Verify zero dangling imports**: Confirm no file in production code or tests imports a removed symbol.
* **Run full affected test suites**: Execute all unit, feature, and caller test suites after the final edit; report only checks actually run after the last change.
* **Deliver concise report**: Output before/after line counts (total and non-blank), net repository diff, grouped structural changes across files, verified test counts, and (if below target ratio) the readability floor explanation with next architectural options.
