"""What changed since a review item's last successful review, written to refs/ before the run starts.

The baseline is the ``base_tree`` of that run's AGENT_STARTED (the tree the reviewer was shown; a
reviewer's finish record carries its first turn's tree). Every review start pins its tree, so
``git gc`` keeps the next baseline. Any doubt about the baseline means no increment: the full diffs
are listed anyway."""
from __future__ import annotations

import logging
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Set

from ..core.gittree import _git
from ..core.runs import pair_runs, turn_of
from . import gitsnap
from .manifest import file_stem

log = logging.getLogger("blast.agents")


def last_reviewed_tree(entries: Sequence[Mapping[str, Any]], item: str) -> Optional[str]:
    """The ``base_tree`` of ``item``'s latest run that finished ok and got a REPORT before its next run."""
    end = len(entries)
    for run in reversed(pair_runs(list(entries), item=item)):
        started, finished = run["started"], run["finished"]
        after, end = entries[run["start_idx"] + 1:end], run["start_idx"]
        if turn_of(started.get("work")) or (finished or {}).get("outcome") != "ok":
            continue
        if any(e.get("action") == "REPORT" and e.get("item") == item for e in after):
            return started.get("base_tree")
    return None


def _files(entries: Sequence[Mapping[str, Any]], keys: Iterable[str]) -> Set[str]:
    """Every file any run of ``keys`` recorded as changed (a later revert drops it from the latest)."""
    wanted = set(keys)
    return {f["path"] for run in pair_runs(list(entries)) if run["started"].get("item") in wanted
            for f in (((run["finished"] or {}).get("data") or {}).get("git") or {}).get("files") or ()
            if isinstance(f, Mapping) and f.get("path")}


def _diff(cwd: str, last: str, now: str, files: Set[str]) -> Optional[Dict[str, Any]]:
    if any(_git(cwd, "cat-file", "-e", f"{t}^{{tree}}") is None for t in (last, now)):
        return None
    # A renamed file is listed under its new path: keep the old one too.
    renames = _git(cwd, "diff", "--name-status", "-z", "-M", "--diff-filter=R", last, now)
    if renames is None:
        return None
    parts = renames.split("\0")
    paths = files | {old for old, new in zip(parts[1::3], parts[2::3]) if new in files}
    spec = [f":(literal){p}" for p in sorted(paths)]
    text = _git(cwd, "diff", "--no-color", "-M", last, now, "--", *spec)
    numstat = _git(cwd, "diff", "--numstat", "-M", last, now, "--", *spec)
    if text is None or numstat is None:
        return None
    rows = [line.split("\t") for line in numstat.splitlines()]
    return {"text": text, "files": [r[-1] for r in rows],
            "added": sum(int(r[0]) for r in rows if r[0].isdigit()),
            "deleted": sum(int(r[1]) for r in rows if r[1].isdigit())}


def compute_increment(t: Mapping[str, Any], cwd: str, task: str, item: str, tree: str,
                      reviewed: Sequence[str]) -> Optional[Dict[str, Any]]:
    """Same recipient and file scope for preview and launch. Only launch publishes the diff."""
    entries = t.get("entries") or []
    last, files = last_reviewed_tree(entries, item), _files(entries, reviewed)
    out = _diff(cwd, last, tree, files) if last and files else None
    if out is None:
        return None
    out["text"] = out["text"] or "No change in the reviewed files since your last review.\n"
    return {"ref": f"refs/{task}/{file_stem(item)}.incr.diff", "base": last, **out}


def increment(eng: Any, t: Mapping[str, Any], cwd: str, task: str, item: str, tree: str,
              reviewed: Sequence[str]) -> Optional[Dict[str, Any]]:
    """Pin ``tree`` for this review and write ``refs/<task>/<file_stem(item)>.incr.diff``: the changes to the
    ``reviewed`` items' files since the last review's tree. ``{"ref", "base", "files", "added", "deleted"}``,
    or None (no baseline, a lost tree, no file list); never fails the run."""
    try:
        run_id = str(t.get("run_id") or tree)
        pin = "/".join(gitsnap._ref_part(p) for p in (task, item))
        _git(cwd, "update-ref", f"refs/blast/{pin}/reviewed/{gitsnap._ref_part(run_id)}", tree)
        name = f"{file_stem(item)}.incr.diff"
        root = eng.refs_dir(task)
        if root.is_symlink():
            return None
        path = root / name  # not resolved: a symlink here is removed, never written through
        path.unlink(missing_ok=True)  # an earlier round's increment must not pass for this one
        out = compute_increment(t, cwd, task, item, tree, reviewed)
        if out is None:
            return None
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("x", encoding="utf-8") as stream:
            stream.write(out.pop("text"))
        return out
    except Exception:
        log.warning("task %s item %s: no incremental diff", task, item, exc_info=True)
        return None
