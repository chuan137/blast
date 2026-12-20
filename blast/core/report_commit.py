"""Local Git checkpoints for accepted REPORTs in isolated task worktrees."""
from __future__ import annotations

import os
import subprocess
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Optional, Sequence

from . import gittree
from .common import merge_refs, summary_text
from .items import ItemRejected, is_comment_run
from .runs import pair_runs


def _git(cwd: str, *args: str, data: Optional[str] = None) -> str:
    try:
        p = subprocess.run(["git", "-C", cwd, *args], input=data, capture_output=True,
                           text=True, timeout=30, errors="replace")
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ItemRejected(f"report commit: git {args[0]} failed: {exc}") from exc
    if p.returncode:
        raise ItemRejected(f"report commit: git {args[0]} failed: {p.stderr.strip()}")
    return p.stdout.strip()


def _cas_prepare(run: Mapping[str, Any], task: str, tree: str) -> Optional[tuple]:
    """Validate and stage a compare-and-swap commit.  Returns ``(cwd, branch, head, sha)``
    when there are changes to commit, or ``None`` when ``tree`` already matches HEAD (nothing
    to do).  Raises ``ItemRejected`` for every precondition failure.

    Shared by :func:`publish` and :func:`publish_wip`.
    """
    cwd = run["cwd"]
    branch = "refs/heads/" + gittree.branch_name(task)
    if _git(cwd, "symbolic-ref", "HEAD") != branch:
        raise ItemRejected(f"report commit: expected {branch}")
    head = _git(cwd, "rev-parse", "HEAD")
    base = _git(cwd, "rev-parse", "HEAD^{tree}")
    if run.get("base_head", head) != head:
        raise ItemRejected("report commit: HEAD changed during the run")
    if tree == base:
        return None
    if base not in (run["base_tree"], run.get("prior_base")):
        raise ItemRejected("report commit: the run started with uncommitted changes; reconcile the worktree first")
    return cwd, branch, head, base


def writer_run(task: Mapping[str, Any], key: str, role: str, roots: Sequence[str],
               agent_run: Optional[Mapping[str, Any]],
               approved: Optional[Mapping[str, str]] = None) -> Optional[dict]:
    """Never infer ownership from a dirty checkout or a REPORT's author."""
    if not task.get("worktree"):
        return None
    runs = [r for r in pair_runs(task["entries"], item=key) if not is_comment_run(r["started"])]
    live = [r["started"] for r in runs if not r["finished"]]
    if not live:
        return None
    run = live[-1]
    if len(live) != 1 or run["role"] != role or (agent_run or {}).get("run_id") not in (None, run["id"]):
        raise ItemRejected("report commit: cannot identify a unique active writer")
    cwd = run.get("cwd")
    if not cwd or not run.get("base_tree"):
        raise ItemRejected("report commit: writer has no recorded checkout or baseline")
    path = Path(cwd).resolve()
    root = next((r for r in roots if gittree.worktree_path(r, task["task"]) == path), None)
    if root is None or any(os.environ.get(k) for k in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR")):
        raise ItemRejected("report commit: expected the registered task worktree without Git path overrides")
    if (Path(_git(cwd, "rev-parse", "--show-toplevel")).resolve() != path or
            f"worktree {path}" not in _git(str(root), "worktree", "list", "--porcelain").splitlines()):
        raise ItemRejected("report commit: unregistered task worktree")
    # A yield or interrupted run of this same writer may have left its own recorded
    # changes. Carry them only when both ends of that snapshot are accounted for.
    prior_base = run["base_tree"]
    for previous in reversed(runs[:-1]):
        start = previous["started"]
        snapshot = ((previous["finished"] or {}).get("data") or {}).get("git") or {}
        if (not run.get("base_head") or start.get("base_head") != run["base_head"]
                or start.get("cwd") != cwd or start.get("role") != role or snapshot.get("shared")
                or not snapshot.get("tree") or not start.get("base_tree")
                or (snapshot["tree"] != prior_base
                    and not _approved_gap(cwd, snapshot["tree"], prior_base, approved or {}))):
            break
        prior_base = start["base_tree"]
    return {**run, "prior_base": prior_base}


def _approved_gap(cwd: str, old: str, new: str, approved: Mapping[str, str]) -> bool:
    """Whether ``new`` differs from ``old`` only in approved paths that hold the approved content.
    False when git cannot tell."""
    def differ(a: str, b: str, *paths: str) -> Optional[list]:
        out = gittree._git(cwd, "diff-tree", "-r", "--name-only", "-z", "--no-renames", a, b, "--", *paths)
        return None if out is None else [p for p in out.split("\0") if p]

    changed = differ(old, new)
    return bool(changed) and all(p in approved and differ(approved[p], new, p) == [] for p in changed)


def _pin(task: str, report: str) -> str:
    return f"refs/blast/{task}/reports/{report}"


def reported_tree(cwd: str, task: str, started: Mapping[str, Any], entries: list) -> Optional[str]:
    """Diff the accepted revision even if the worker edited files again before exiting."""
    for entry in reversed(entries):
        if entry["id"] == started["id"]:
            break
        if entry.get("action") == "REPORT" and entry.get("item") == started["item"]:
            if not any(r.get("type") == "commit" and r.get("relation") == "report"
                       for r in entry.get("refs") or []):
                # No commit means the accepted tree was HEAD, even if the worker edited later.
                return (gittree._git(cwd, "rev-parse", "--verify", f"{started['base_head']}^{{tree}}") or "").strip() or None
            pin = _pin(task, entry["id"])
            return (gittree._git(cwd, "rev-parse", "--verify", f"{pin}^{{tree}}") or "").strip() or None
    return None


@contextmanager
def publish(run: Mapping[str, Any], report: dict, tree: str) -> Iterator[None]:
    """Under the board lock, publish exactly the tree checked by the report rules.

    Compare-and-swap the branch and the audit pin together. Never check out files.
    Undo both refs and restore the old index tree if the board append fails.
    """
    task = report["task"]
    prepared = _cas_prepare(run, task, tree)
    if prepared is None:
        yield
        return
    cwd, branch, head, base = prepared
    index = _git(cwd, "write-tree")
    if index not in (base, tree):
        raise ItemRejected("report commit: the index contains separate staged changes")
    if gittree.tree(cwd) != tree:
        raise ItemRejected("report commit: files changed during validation")
    message = (f"{summary_text(report['summary'])}\n\nBlast-Task: {task}\n"
               f"Blast-Item: {report['item']}\nBlast-Report: {report['id']}\n")
    sha = _git(cwd, "commit-tree", tree, "-p", head, data=message)
    if _git(cwd, "symbolic-ref", "HEAD") != branch:
        raise ItemRejected("report commit: branch changed during validation")
    pin = _pin(task, report["id"])
    report["refs"] = merge_refs(report.get("refs"), [{"type": "commit", "value": sha, "relation": "report"}])
    _git(cwd, "update-ref", "--stdin", data=f"update {branch} {sha} {head}\ncreate {pin} {sha}\n")
    try:
        if index != tree:
            _git(cwd, "read-tree", "-i", "-m", index, tree)
        yield
    except BaseException:
        _git(cwd, "update-ref", "--stdin", data=f"update {branch} {head} {sha}\ndelete {pin} {sha}\n")
        if index != tree and _git(cwd, "write-tree") == tree:
            _git(cwd, "read-tree", "-i", "-m", tree, index)
        raise


@contextmanager
def publish_wip(run: Mapping[str, Any], task: str, item: str, tree: str, *,
                message: str) -> Iterator[None]:
    """Under the board lock, commit uncommitted worktree changes as a WIP checkpoint.

    Mirrors :func:`publish`'s compare-and-swap logic but:
    - commits with a caller-supplied WIP/yield message instead of a Blast-Report message;
    - does NOT create a ``refs/blast/<task>/reports/<id>`` audit pin;
    - does NOT mutate any report dict or its refs.

    Skips the commit (and yields without doing anything) when:
    - ``tree`` already equals HEAD (nothing uncommitted), OR
    - ``tree == run["base_tree"]`` (the writer made no new changes since the run started).

    Rolls back the branch update and restores the index if the board append (the ``yield``
    body) raises.
    """
    if tree == run.get("base_tree"):
        # The writer made no changes since the run started; nothing to commit.
        yield
        return
    prepared = _cas_prepare(run, task, tree)
    if prepared is None:
        yield
        return
    cwd, branch, head, base = prepared
    sha = _git(cwd, "commit-tree", tree, "-p", head, data=message)
    if _git(cwd, "symbolic-ref", "HEAD") != branch:
        raise ItemRejected("report commit: branch changed during validation")
    _git(cwd, "update-ref", "--stdin", data=f"update {branch} {sha} {head}\n")
    # Sync the index to the new HEAD so the working tree reads as clean.
    _git(cwd, "read-tree", "-i", "-m", base, tree)
    try:
        yield
    except BaseException:
        _git(cwd, "update-ref", "--stdin", data=f"update {branch} {head} {sha}\n")
        # Restore the index to the old base so it matches the original HEAD.
        if _git(cwd, "write-tree") == tree:
            _git(cwd, "read-tree", "-i", "-m", tree, base)
        raise
