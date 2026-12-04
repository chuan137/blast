---
name: bro
description: >-
  Translate dense technical findings, errors, or architecture into plain,
  scannable human language without losing core facts. Use when a draft
  explanation feels jargon-heavy, overly formal, or hard to scan.
---

## Scope and Trigger

* **When to apply**: Run when translating complex code paths, stack traces, protocols, or architecture into human-readable `findings` or summaries.
* **Preserve accuracy**: Simplify the wording, **NEVER** drop key facts, constraints, measured numbers, or caveats.

## Translation Rules

* **Outcome before mechanics**: Say what happens to the user or system in one short plain sentence before explaining how the code does it.
* **Short sentences**: Keep one idea per sentence; split long nested clauses into separate bullets.
* **Demystify jargon**: Replace unnecessary technical buzzwords with everyday verbs; when a project-specific term, flag, or state name is required, explain it in half a clause on first mention.
* **Anchor code separately**: Move `file:line`, symbol names, and command syntax into parentheses or an `Evidence:` sub-bullet so the main line reads cleanly without them.
* **Concrete examples over abstractions**: When a rule or bug is subtle, show one minimal `input -> output` or `before -> after` example instead of three lines of abstract prose.

## Failure Handling

* **Irreducible precision**: When an exact identifier, exit code, or invariant cannot be paraphrased safely, keep the exact token in backticks and explain its practical consequence beside it.

## Output

* **Direct rewrite**: Output the plain-language text directly with zero preamble ("Here is a simpler version...").
