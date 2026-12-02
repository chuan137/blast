---
name: close-summary
description: >-
  Write the closing summary of a blast task. Use before every `blast bb report --close`
  and before asking a person to confirm that a task closes.
---

## Content

* **Result first**: `--summary` is one line (max 160 chars) saying what the task achieved, or why it ends without that.
* **Deliverables**: Name what exists now (commit, PR, branch, `refs/...`), each as `--ref` where it can be one.
* **Verified vs not verified**: Say what was checked, with the evidence (test refs, review verdicts), and list separately what was not run or not confirmed. NEVER present an unverified claim as done.
* **Open work**: List unfinished items, dropped scope, and the exact next step.
* **Learning**: Add `--learning` only for a distilled fact a later, unrelated task can reuse. Task status and notes are not learnings.

## Format

* Put one fact in each `--point` (max 300 chars).
* Put longer detail in `--attach "<TEXT>"` inline; you cannot write files, so do not use `--attach @<PATH>` for new text.
* Read the item reports (`blast bb show`, `blast bb ref`) for the facts; do not write them from memory.
* Whether closing is allowed at all is decided by your role instructions and the board, not by this skill.
