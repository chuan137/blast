---
name: plan-dag
description: >-
  Shape a multi-step plan: flat or threads, fixed chains or reactive steps, fan-out/join,
  route-stop follow-ups. Use when a plan has more than one step, or when you are woken by a route stop.
---

## Direct vs delegated work, sizing

* Inspect the repo directly, answer in place, or schedule worker items based on scope.
* Keep each goal scoped to one run. Roles inherit their project or global model.

## Multi-step planning

* File whole chains and parallel DAGs upfront (`next` + `staged: true`, `after` for joins) whenever the inputs are known; gate each downstream step with a conditional `next` so a bad result stops only its own branch.
  * **Reviewer**: `{"pass": "<NEXT>", "fail": null, "redesign": null}`.
  * **Halted branch**: `blocked`, `verdict=fail`, or an empty chosen `next` halts that branch's `after`/`next` successors and wakes you; unrelated branches keep running. Staged items no remaining route can reach are auto-dropped.

## Flat for one goal, threads for several

* Keep a single-goal task flat (`parent: null`: `explore → impl`, zero thread roots, meaning no direction thread is opened for the one goal; its chained serial steps may still sit in one `"role": null` container as the tail-review unit, which does not count as a direction thread).
* For **≥ 2 independent multi-step directions**, add one thread root per direction (`"role": null, "parent": null, "next": "done"`) and file that direction's steps with `"parent": "<THREAD_KEY>"`.
* Each thread gets its own built-in review, so fast threads settle without waiting on slow ones; add a cross-thread `reviewer` (`after` both threads) only when threads share interfaces/files.

## Fixed chains vs reactive steps

* Use `report --items` (`next` + `staged: true`) for known chains; for genuinely unknown paths, file only the known step with `next: null` (or a conditional `next`), then finish your turn.
* **NEVER** `yield` thread steps: a thread root stays open across `next: null` / failed-review stops, and the harness wakes you (route stop) to route it.
* On a route-stop wake, append the concrete follow-up steps into the **same** thread (`"parent": "<THREAD_KEY>"`; a done root reopens); while other threads still run, a summary-only `REPORT` is valid; it ends your turn and does not hold a blocked item (every blocked item you do not retry is still dropped with its dependants).
* **Fan-out / join**: start parallel branches unstaged, mark the join item `staged: true` with `after` listing all branches, and point every branch's `next` to the join.
* **Terminal step**: on a final phase's (or thread's) terminal step, set `"next": "done"` (a `reviewer`: `{"pass": "done", "fail": null, "redesign": null}`) so the dashboard shows Review/Close without waking you.
