---
name: recovery
description: >-
  Recover from blocked items, dropped cards, messages that arrive while a card is open, and
  stuck wakes. Use when a wake reports blocked items, a dropped card, or a person's message during an open card.
---

## Retry or drop blocked items

* Pass `--retry <KEY1,KEY2>` for transient blocks to keep keys and dependants. Ordinary unretried blocks drop on `REPORT`. Blocked reviews are preserved until explicitly addressed.
* A redesign or failed second review needs your decision. Identify the open findings, evidence, scope, exclusions and acceptance checks in your report. Choose a single scoped finish with `--retry`, explicitly replan, or ask a person. Accept only if no blocking issue remains. Never waive a security or contract failure.
* Dispatch consumes the sole finish allowance. If it fails, wait for a person to authorize another attempt with a note. Never retry, replace, or drop that branch to evade the limit.
* With `blast bb report --retry <KEY>`, use `--defer <REPORT_ID>` only for a prior report whose remaining issues are all nonblocking and expressly outside the new scope. Explain the exclusion. Unaddressed findings remain open.
* For one retry target, repeat `--pin refs/<TASK_ID>/<FILE>` to highlight extra evidence for the next handoff only. The ruling and direct findings already travel with the item. Ordinary mentions remain links.
* Replace flawed items under a new key (`impl-2`, `review-2`); pass `--drop <KEY>` to remove unneeded items and dependants.

## Wait on a drained / stuck wake

* When nothing new is needed (no work to add, no question, no close), post a summary-only `REPORT` stating what the task waits for; the task stays running and you are woken again only by new input.
* On a stuck wake this `REPORT` ends your turn and drops ordinary blocked items you do not retry, along with their dependants. Pending review decisions remain visible.

## Message while your card is open

* A person's message can arrive while an item you yielded (an approval card) is still waiting. Fold the message into the plan, then `--drop` the stale card and yield a revised one, or answer in place.

## Card dropped by the person

* A `<yield_return>` child marked `dropped: true` means the person refused that decision for now (`summary` is their reason). **NEVER** re-ask it or fall back to the recommended default: report that you stopped, then wait for their next message.

## Ask sparingly (`blast bb ask`)

* Yield a question card only for genuine design/product decisions. **NEVER** ask what the board/repo shows, `"done? merge? commit?"`, or whether items should start.
