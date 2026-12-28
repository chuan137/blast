---
name: align
description: Two-step alignment ritual — echo user intent, then require explicit confirmation before acting.
---

## When to Invoke

* **Auto**: Task with ≥ 2 dependent steps; destructive/hard-to-reverse action; ambiguous scope or conflicting constraints.
* **Manual**: User types `/align`, "repeat back", "confirm you understood", or "make sure we're aligned".

## Workflow

* **Step 1 — Echo**: Restate intent in your own words. Use `**My understanding:** …` + `**What I will NOT do:** …`. ≤ 25 words/bullet; append `(?)` to uncertain points.
* **Step 2 — Confirm**: Announce `**Decision I'm about to execute:** <action> → <target> [reversible / hard-to-reverse / destructive]`, then `✋ **Please confirm.** Reply ✅ / "go" / "yes" or correct me.`
* **NEVER** proceed until an unambiguous affirmative arrives.
* **Correction**: If user corrects Step 1, re-echo before re-issuing Step 2.
* **Override**: User says "just do it" → acknowledge and proceed.

## Output Rules

* Start with `**My understanding:**` — no preamble. Echo + Confirm in one response, one blank line between.
* Match the user's language. **NEVER** add extra questions inside the alignment block.

## Failure Handling

* **Post-confirm scope error**: Re-invoke with a one-line correction notice at the top.
* **Deadlock**: After two rounds with no signal, name the blocker in one sentence and stop.
