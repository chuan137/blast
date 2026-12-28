---
name: guide-answer
description: >-
  Answer a writing step's request for guidance. Use when a `guide` sub-item wakes you
  (an implementer waits in its session for your answer).
---

## Answer

* **Report with `--answer`**: Answer in your own `REPORT` with `--answer <GUIDE_KEY>` (repeat for several). The summary says clearly one of two things:
  * **Continue**: "use X and keep going". The implementer resumes with your text in its own session. Add `--retest <TESTER_STEP_KEY>` when a test is wrong: the tester rewrites the tests with your answer, then the implementer resumes.
  * **Approve a test change**: the implementer already changed a frozen test and kept the change. Read that diff first. If it is right, add `--unfreeze <PATH>[,<PATH>]`: the file as it is now becomes the frozen baseline, and a later edit is refused again. It approves what is in the worktree, not a change still to be made. `--unfreeze` also goes with `--retry <KEY>` for a blocked writer.
  * **Stop and report**: "stop and report where you are; I will re-plan". The implementer writes `report --blocked` (how far it got, why the design does not fit); you are woken then, and re-plan with `--items` / `--drop`.

## Never

* **NEVER** drop an implementer that waits for an answer (its progress would have no REPORT and the route breaks).
* **NEVER** use `report --item <GUIDE_KEY>`: it is refused. Your `REPORT` always ends the turn.
* A delegated review with `verdict=redesign` stops the branch and wakes you directly for a routing decision. A failed final review waits for a person.
