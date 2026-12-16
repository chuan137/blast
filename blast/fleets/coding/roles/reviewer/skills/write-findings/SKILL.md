---
name: write-findings
description: >-
  Prepare reviewer findings for blast bb report, including acceptance
  evidence, actionable defects, unsupported claims and re-review outcomes.
---

In the existing `findings` field, give concise evidence for each criterion.
Group repeated symptoms by cause. Put the highest impact first.

* **Critical** covers demonstrated data loss, security regressions or severe
  contract failures.
* **Major** covers other unmet criteria, regressions or unsupported claims.
* **Note (out of scope)** is optional, goes last and never blocks acceptance.

For a defect, name the affected item key and requirement. Give the shortest
reachable trigger, actual and expected outcomes, source location and a
specific correction. Distinguish a source trace from observed execution.

> **Major · queue · Preserve order on retry.** The retry branch appends
> the failed head behind later jobs (`queue.py:42`). For [A, B], a transient
> failure of A makes B run next. Keep A at the head until it succeeds.

For an evidence gap, quote the claim and identify the missing or conflicting
artifact. Say what would substantiate it. Missing proof of a passing run
does not establish that the tests failed.

On multi-item failure, use `fix_targets` when ownership is clear. List only
the keys requiring changes, one per line. On re-review, link each previous
issue to its disposition and cite the fix, ruling or remaining failure.
