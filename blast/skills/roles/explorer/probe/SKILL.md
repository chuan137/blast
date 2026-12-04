---
name: probe
description: >-
  Test an unverified technical assumption with a minimal disposable script and
  map the blast radius of a planned change. Use before implementation when
  runtime behavior, library/tool mechanics, or cross-module impact is uncertain.
---

## Scope and Trigger

* **When to apply**: Run when a plan depends on an unverified runtime behavior, API/tool quirk, performance bound, or potentially wide impact radius.
* **Empirical proof only**: Replace textual guessing with executed commands and measured outputs. **NEVER** modify tracked repository files; write all disposable probe scripts under `/tmp`.

## Probe Workflow

* **State the falsifiable hypothesis**: Name the exact premise being tested and what concrete output proves or disproves it before running anything.
* **Run the smallest real probe**: Write a minimal, self-contained script in `/tmp` (or run a targeted read-only command) against the real runtime, parser, schema, or fixture — **NEVER** mock away the mechanism under test.
  * Cap probe scope to the single unknown; **NEVER** build a full prototype implementation.
* **Map the blast radius**: For any planned change or deletion, enumerate every caller, schema consumer, CLI flag, API endpoint, UI view, and test touching the target (`Grep`, `Glob`, static/runtime checks).
  * Distinguish **Direct callers** from **Transitive / persisted-state impacts** (files on disk, JSONL logs, caches, URLs).
* **Prove safety with execution**: When claiming a small edit or refactor is safe, cite the exact check/command that verified zero unexpected callers or invariants broken.

## Failure Handling

* **Blocked environment**: If a required binary, fixture, or service is unavailable, report the exact failing command and error; **NEVER** extrapolate an unrun probe result.
* **Disproved premise**: If the probe refutes the planned approach, stop expanding the probe, document the counterexample (command + output), and set `recommendation` to `rework` or `stop`.

## Output

* **Evidence-first `findings`**: Report the hypothesis, exact command/script run, observed output/numbers, blast-radius inventory (`file:line`), and verdict (`Measured: holds` / `Measured: disproved`).
* **Actionable `recommendation`**: Set `proceed` only when the premise is measured true and blast radius is bounded; otherwise set `rework` or `stop` with the concrete blocker or alternative.
