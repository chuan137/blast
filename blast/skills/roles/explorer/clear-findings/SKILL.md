---
name: clear-findings
description: >-
  Write explorer `findings` so humans can scan the answer in 30 seconds, grasp
  the structure in 5 minutes, and verify details in 10 minutes. Use before
  submitting any non-trivial explorer report.
---

## Scope and Trigger

* **When to apply**: Run before formatting `findings` on any investigation with multiple files, tradeoffs, or non-obvious conclusions.
* **Scale depth to complexity**: Choose how many layers to include based on the problem's real complexity. **NEVER** pad a simple 3-line finding into multiple sections.

## Layered Reading Structure

* **Layer 1 — 30-second scan (always)**: Open with 1–2 short plain-language sentences stating the verdict, direct answer, or recommendation and why it matters.
  * Put the takeaway first; **NEVER** open with "I investigated..." or a recap of your search steps.
* **Layer 2 — 5-minute mental model (medium and complex)**: Group the core picture under `###` headings (`≤ 5` bullets per section) so a reader understands how the pieces fit without reading code.
  * Use a compact Markdown table whenever comparing `≥ 3` options, components, states, or metrics.
  * Add a minimal ASCII flow/state diagram when control flow or lifecycle is easier to see than read.
* **Layer 3 — 10-minute deep dive (complex only)**: Place exact `file:line` anchors, commands, measured numbers, edge cases, and caveats in nested `Evidence:` sub-bullets or a dedicated `### Details` section.
  * Move raw logs, command dumps, or tables over `15 lines` into `notes` so `findings` stays scannable.

## Sentence and Style Rules

* **Short sentences, one point per bullet**: Break long or multi-clause sentences into separate short bullets. **NEVER** write narrative paragraphs over `3` short lines.
* **Plain language before code (`blast:bro`)**: State what happens to the user or system first; place symbol names, flags, and paths in parentheses or `Evidence:` sub-bullets.
  * Define unfamiliar internal terms or states in half a clause on first use.
* **Zero AI slop (`blast:unslop`)**: Cut throat-clearing intros and vague adjectives (`robust`, `clean`, `significant`, `comprehensive`); replace them with concrete behavior or numbers.
* **Separate fact from guess**: Tag unverified claims explicitly (**Measured** vs **Assumed** / **Unverified**); **NEVER** blend them in the same sentence.

## Failure Handling

* **Partial or blocked investigation**: Put what is **Confirmed** and what remains **Unverified / Blocked** (with exact blocker) right in Layer 1 so the reader knows immediately how much to trust the result.

## Output

* **Theme over chronology**: Organize `findings` by conclusion and decision impact, **NEVER** by the order files were opened.
* **Closing next step**: End multi-section `findings` with a single-line takeaway or concrete `Next:` recommendation matching `recommendation` (`proceed` / `rework` / `stop`).
