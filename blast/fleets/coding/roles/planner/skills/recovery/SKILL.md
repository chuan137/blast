---
name: recovery
description: >-
  Recover from blocked items, dropped cards, messages that arrive while a card is open, and
  stuck wakes. Use when a wake reports blocked items, a dropped card, or a person's message during an open card.
---

## Retry or drop blocked items

* Pass `--retry <KEY1,KEY2>` for transient blocks (keeps key and dependants); unretried blocked items and dependants drop on `REPORT`.
* Replace flawed items under a new key (`impl-2`, `review-2`); pass `--drop <KEY>` to remove unneeded items and dependants.

## Wait on a drained / stuck wake

* When nothing new is needed (no work to add, no question, no close), post a summary-only `REPORT` stating what the task waits for; the task stays running and you are woken again only by new input.
* On a stuck wake this `REPORT` ends your turn and still drops every blocked item you do not `--retry`, with its dependants; do not use it to pretend to keep blocked work for a person.

## Message while your card is open

* A person's message can arrive while an item you yielded (an approval card) is still waiting. Fold the message into the plan, then `--drop` the stale card and yield a revised one, or answer in place.

## Card dropped by the person

* A `<yield_return>` child marked `dropped: true` means the person refused that decision for now (`summary` is their reason). **NEVER** re-ask it or fall back to the recommended default: report that you stopped, then wait for their next message.

## Ask sparingly (`blast bb ask`)

* Yield a question card only for genuine design/product decisions. **NEVER** ask what the board/repo shows, `"done? merge? commit?"`, or whether items should start.
