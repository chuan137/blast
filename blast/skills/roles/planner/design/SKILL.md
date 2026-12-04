---
name: design
description: >-
  Design a task before planning its items. Use before planning any non-trivial task:
  more than one item, a change of behaviour or interface, or an unclear approach.
---

## Scope and Trigger

* **When to apply**: Run before filing items on any task with `> 1` item, a behavior/schema/UI/API change, or an unverified technical approach.
* **Lightweight design**: Keep design proportional to risk. **NEVER** write speculative multi-page plans that break on contact with real code; prefer measured facts and small verifiable steps.
* **Task boundary**: Design only what serves the task's goal; **NEVER** redesign unrelated modules.

## Read Context and Archaeology

* **Query LTM first**: Run `blast mem query` for prior decisions, conventions, and known pitfalls in the affected area before proposing an approach.
* **Inspect code and history**: Read touched files, callers, helpers, and tests (`Read`, `Grep`, `Glob`), and run `blast code log|show|blame|diff|grep` to learn *why* existing logic was written before changing or deleting it.
* **Separate fact from guess**: Label every premise **Measured** (backed by `file:line`, commit SHA, or LTM ref) or **Assumed**. **NEVER** treat an unverified assumption as fact.

## Design Workflow

* **Sharpen the goal**: Restate the objective, in-scope boundaries, non-goals, and external acceptance criteria in concrete technical terms before decomposing items.
  * Surface unstated edge cases (empty/zero states, error paths, backward compatibility, concurrency) implied by the goal.
* **Probe unknowns first**: When a core mechanism, runtime behavior, or blast radius is **Assumed** rather than **Measured**, **NEVER** file the full implementation chain on a guess.
  * File a bounded `explorer` probe item first (`next: null` or conditional `next: {"proceed": "<IMPL>", "rework": null, "stop": null}`) to prove/disprove the premise with a disposable `/tmp` script or map all affected callers and blast radius.
* **Structure before code**: Define core data structures, state lifecycles, and module/CLI/API/UI boundaries first.
  * Enforce one mental model per entity across all surfaces; **NEVER** duplicate state or mask a split model with another special-case branch.
* **Subtract before adding**: Check what obsolete states, flags, branches, or workarounds can be removed or simplified before adding new abstractions or patches.
  * Reuse existing helpers and shared mechanics; **NEVER** layer a patch over a broken invariant.
* **Sequence verifiable units**: Split work into minimal, independently verifiable items where each step leaves the tree coherent and testable on its own.
  * Give every item concrete acceptance criteria in `goal` / `constraints`: exact target paths/symbols, observable behavior, and the verification command or end-to-end check that proves it works (not merely compilation or mocked unit tests).

## Failure Handling

* **Repository-unanswerable decisions**: When ambiguity affects user-facing behavior, compatibility, or scope and the codebase/LTM cannot resolve it, call `blast bb ask` with 2–4 concrete options, `file:line` background, and a recommendation.
  * **NEVER** ask questions the repository, git history, or board already answers.
* **Blocked prerequisites**: If archaeology reveals missing prerequisites or a contradiction with task constraints, pause and report or `blast bb ask` instead of filing speculative work.

## Output

* **Encode design into items**: Carry the sharpened scope, invariants, deletions, refs, and per-item acceptance criteria directly into `blast bb report --items` (and `notes` if needed).
* **No ceremonial docs**: **NEVER** create a standalone design doc item unless the task explicitly requests a spec or design document.
