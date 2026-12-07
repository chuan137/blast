---
name: unslop
description: >-
  Strip AI prose filler, vague buzzwords, throat-clearing intros, and
  repetitive padding from draft findings and reports. Use as a final pass
  before submitting `blast bb report`.
---

## Scope and Trigger

* **When to apply**: Run as a tight editing pass on draft `findings`, `summary`, or `notes` before `blast bb report`.
* **Meaning preserved**: Cut noise only; **NEVER** delete `file:line` citations, commands, measured counts, or failure caveats.

## Editing Rules

* **Cut throat-clearing**: Delete opener and closer filler ("I have completed the investigation...", "In summary, this analysis shows...", "It is worth noting that...").
* **Ban vague buzzwords**: **NEVER** leave empty modifiers (`robust`, `comprehensive`, `seamless`, `pivotal`, `delve`, `leverage`, `significant`, `holistic`, `streamline`). Replace each with a concrete fact, count, or behavior — or delete it.
* **Kill process narration**: Delete chronological recaps of what you searched or read unless a dead end itself disproves a hypothesis.
* **Deduplicate claims**: State each finding once; **NEVER** repeat the same point in the intro, bullets, and closing paragraph.
* **Prefer active, concrete verbs**: Replace weak nominalizations ("performs validation of", "facilitates handling of") with direct verbs ("validates", "handles").

## Failure Handling

* **Uncertain facts**: **NEVER** hide uncertainty behind soft hedges ("generally tends to", "may potentially"). Tag the claim explicitly as **Assumed** or **Unverified** and name what would verify it.

## Output

* **Tighter text only**: Return the cleaned report directly; **NEVER** list what edits you made.
