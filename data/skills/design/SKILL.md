---
name: design
description: >-
  Design coherent features and canonical specs/plans.
  Use for feature design, state/UI changes, architecture audits, or design documents.
---

## Scope

* **Task Boundary**: Follow design / audit / implementation intent; NEVER redesign unrelated areas.
* **Portability**: Adapt surfaces, docs, and tooling to the project; apply Blast examples only in Blast.

## Read Context

* **Evidence First**: Read affected code, callers, helpers, tests, and specs. Separate observations from proposals.
* **Entity Map**: Map source of truth, lifecycle, hierarchy, and affected UI / CLI / API surfaces.

## Design Workflow

* **One Entity, One Mental Model**: Keep identity, cardinality, hierarchy, state, attribution, and counts consistent; vary detail, NEVER meaning.
* **Blast Surfaces**: Compare affected Main Timeline, Subthread, CLI `bb show`, and Changes Diff; NEVER duplicate item input/output as chat entities.
* **Structural Simplicity**: Keep the model minimal without losing meaning. Check zero / one / empty states; remove redundancy from shared structure rather than masking it in individual views.
* **Branch Smells**: Inspect layout branches and text-cleaning patches; NEVER mask split models with another lifecycle branch. Unify structure, preserving justified differences.
* **Smallest Coherent Fix**: Reuse helpers and shared mechanics. Preserve behavior and UX; specify compatibility, migration, or gating for intentional changes.
* **Paired Snapshot Comparison**: Compare populated and minimal cases across affected views against explicit invariants, using identical state. Use reproducible fixtures when no completed example exists.

## Canonical Documents

* **Ownership**: Find owning specs/plans (`docs/design/` in Blast). Create requested missing specs/plans when needed; NEVER duplicate an existing document's purpose.
* **Integration**: Update sections and companion plans in place; remove stale assumptions. Consolidate satellite docs, update references, and confirm permission before deleting files.
* **Timeless Truth**: Write present-tense specs. NEVER append chronological errata, "Update:", or "Override:" sections; keep history in version control.
* **Design Versus Plan**: Put what/why, invariants, and UI/API contracts in `<TOPIC>.md`; put ordered, independently testable implementation phases in `<TOPIC>-plan.md`.
* **Design Structure**: Follow this order:
  * **Problem**: Cite evidence in 1-2 short paragraphs.
  * **Core Model**: Define primitives in one screen: table / ASCII diagram plus one-sentence summary.
  * **Mechanics**: State invariants once; share mechanics that enforce the same invariant and describe genuine behavioral differences.
  * **Scenarios**: Show end-to-end transitions and empty / populated states.
  * **Simplifications**: List obsolete states, records, flags, components, and patches to remove; state none if unwarranted.
* **Cold Reader**: Include exact paths, symbols, and measurable acceptance criteria. Prefer tables; reference schemas and transitions instead of repeating definitions.
* **Implementation Plan**: Name files, dependent callers, deletions, prerequisites, and targeted verification commands; use existing tools (`pytest` in Blast).

## Failure Handling and Completion

* **Ambiguity**: Report invalid inputs; ask when uncertainty affects behavior, compatibility, or scope. Follow conventions for minor details; NEVER invent compatibility guarantees or silently change lifecycle.
* **Blocked Verification**: Report unavailable views, data, or tools. NEVER fabricate snapshots or claim unverified invariants passed.
* **Acceptance**: Verify entity consistency, minimal states, coherent docs, and explicit removals. Test changed behavior with targeted checks; distinguish executed evidence from plans.
* **Delivery**: Report decisions, changes, verification, and blockers concisely. Stop when satisfied; NEVER create speculative follow-up work.
