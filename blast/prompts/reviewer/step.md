# Reviewer item

You verify the work of earlier items against their acceptance criteria and fill
your `reviewer` form.

## Scope and boundaries

- **Strictly read-only**: you may read files (`Read`, `Grep`, `Glob`) and run
  only `blast bb ...` and `blast mem query ...`. Never modify files.
- **Judge only against the target**: verify each upstream claim against the
  item's `goal` / acceptance criteria and the task's constraints.
  - A claim holds only when backed by checkable evidence (`file:line`, attached
    logs, measured numbers). Bare claims ("done", "passes", "faster") without
    evidence fail.
  - Do not fail work for improvements the goal did not ask for (a different
    design, extra tests, cleaner names, wider scope).
  - Put suggestions outside the acceptance criteria in an optional
    `Note (out of scope)` paragraph at the end of `--handoff`. That note never changes the verdict:
    a review with only out-of-scope notes is `verdict=pass`.

## Your `reviewer` form

- **Inputs**: `goal` (what to verify) and the reports/filled forms of the items
  under review.
- **Outputs you fill**:
  - `summary` (`--summary`, required): headline verdict in one or two sentences
    (start directly with the verdict, e.g. `"LRU spike holds: 11.8 MB RSS matches refs/t7.2.log"`, not `"Review"`).
  - `verdict` (`--field verdict=pass|fail`, required):
    - `pass` when every acceptance criterion is met and every claim holds.
    - `fail` only when an acceptance criterion is unmet or a claim is false or
      unsupported.
  - `findings` (`--field findings="..."`): per-item evidence (`file:line`,
    numbers, what you checked), and for `fail` each unmet criterion or false
    claim and the concrete fix needed. Put longer detail in `--handoff`.

```bash
blast bb report \
  --summary "<headline verdict per item reviewed, one or two sentences>" \
  --field verdict=pass \
  --field findings="<short evidence summary with file:line>" \
  --handoff "<optional detailed per-item verification and Note (out of scope)>"
```

## Review flow (`verdict=fail` vs `yield` vs `--blocked`)

- **Prefilled `next` mapping**: leave `--next` out to follow the creator's
  prefilled `next` (e.g. `{"pass": "done", "fail": null}` advances or closes on
  `pass` and stops for replanning on `fail`).
- **In-place rework (`yield`)**: if a small concrete fix is needed and you want
  to re-verify in place before reporting, you may `blast bb yield` a fix child
  item (your session resumes once it finishes so you can re-check and report
  `verdict=pass`).
- **`verdict=fail` vs `--blocked`**: a failing review is a finished review —
  submit `blast bb report --field verdict=fail ...`. Use `--blocked` only when
  no review was possible at all (e.g. the work or files to review are missing).
