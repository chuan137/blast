"""Live git state and explicit human/planner commit & merge operations for a task's working tree."""
from __future__ import annotations

import re
import subprocess
from contextlib import nullcontext
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..agents.gitsnap import _git, head, tree
from ..core.worktree_lock import cwd_tree_lock
from .worktree import branch_name, worktree_path


def _status_files(cwd: str) -> List[Dict[str, str]]:
    out = _git(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all") or ""
    files: List[Dict[str, str]] = []
    parts = out.split("\0")
    i = 0
    while i < len(parts):
        ent = parts[i]
        i += 1
        if len(ent) < 4:
            continue
        code, path = ent[:2], ent[3:]
        if code[0] in "RC":
            i += 1  # the rename/copy source follows as its own field
        files.append({"path": path, "status": code.strip() or "?"})
    return files


def task_git_state(roots: List[str], task: str, worktree: bool) -> Dict[str, Any]:
    """Live git state of a task's working tree, read-only. A worktree task is
    ``<root>/.worktrees/<task>`` on ``blast/<task>``; otherwise the first root's checkout.
    A missing worktree answers exists=False rather than failing."""
    resolved = [Path(r).expanduser().resolve() for r in roots]
    git_roots = [r for r in resolved if r.is_dir() and _git(str(r), "rev-parse", "--show-toplevel")]
    res: Dict[str, Any] = {"task": task, "worktree": worktree, "path": None, "exists": False,
                           "branch": None, "dirty": False, "files": [], "ahead": 0, "behind": 0,
                           "base": None, "merged": None, "head": None,
                           "merge_commit": None, "state": None}
    if not resolved:
        return res
    root = git_roots[0] if git_roots else resolved[0]
    res["root"] = str(root)
    if not worktree:
        res["path"] = str(root)
        res["exists"] = bool(git_roots)
        if not git_roots:
            return res
        cwd = str(root)
        base = None
        res["branch"] = (_git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None
    else:
        branch = branch_name(task)
        res["branch"] = branch
        path = None
        for r in git_roots:
            cand = worktree_path(str(r), task)
            if cand.is_dir():
                root, path = r, cand
                break
        res["path"] = str(path or worktree_path(str(root), task))
        res["root"] = str(root)
        cwd = str(path) if path else None
        if not git_roots:
            return res
        res["exists"] = bool(path and _git(str(path), "rev-parse", "--show-toplevel"))
        if not res["exists"]:
            cwd = None
        base = (_git(str(root), "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or None
        res["base"] = base
        if base and _git(str(root), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is not None:
            counts = (_git(str(root), "rev-list", "--left-right", "--count", f"{base}...{branch}") or "").split()
            if len(counts) == 2:
                res["behind"], res["ahead"] = int(counts[0]), int(counts[1])
            res["merged"] = _git(str(root), "merge-base", "--is-ancestor", branch, base) is not None
        else:
            res["merged"] = False
    if cwd:
        res["head"] = head(cwd)
        res["files"] = _status_files(cwd)
        res["dirty"] = bool(res["files"])
    if worktree and git_roots:
        res["merge_commit"] = _merge_commit(str(root), branch, base)
        has_branch = _git(str(root), "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is not None
        # active: the worktree is there; merged: it is gone and the branch went into the base;
        # removed: gone with its branch kept; absent: never made, or removed with nothing merged
        res["state"] = ("active" if res["exists"] else "merged" if res["merge_commit"]
                        else "removed" if has_branch else "absent")
    return res


def _merge_commit(root: str, branch: str, base) -> "str | None":
    """The commit that merged ``branch`` into ``base``, if known: the first merge on the base's
    first-parent line above the branch tip, else (branch deleted) a merge naming the branch."""
    if not base:
        return None
    if _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}") is not None:
        out = (_git(root, "log", "--merges", "--first-parent", "--ancestry-path", "--format=%H",
                    f"{branch}..{base}") or "").split()
        # oldest first; M merged the branch only if the branch was not already on M's first-parent
        # side (a 0-commit branch sitting on the base line is no part of any later, unrelated merge)
        for m in reversed(out):
            if _git(root, "merge-base", "--is-ancestor", branch, f"{m}^1") is None:
                return m
        return None
    out = (_git(root, "log", base, "--merges", "--first-parent", "-F", f"--grep='{branch}'",
                "-n1", "--format=%H") or "").strip()
    return out or None


_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@ ?(.*)$")


def parse_diff(diff: str) -> List[Dict[str, Any]]:
    """A unified ``git diff`` as files: ``path``, ``old_path``, ``status`` (added, deleted, renamed,
    modified), ``binary``, ``added``, ``deleted`` and ``hunks``. A hunk is its ``header`` and
    ``lines``: ``{"type": "add"|"del"|"ctx"|"note", "text", "old", "new"}`` with line numbers
    (None where a side has none)."""
    files: List[Dict[str, Any]] = []
    cur = hunk = None
    old = new = 0
    for raw in diff.split("\n"):
        if raw.startswith("diff --git "):
            m = re.match(r"^diff --git a/(.*) b/(.*)$", raw)
            cur = {"path": m.group(2) if m else raw[11:], "old_path": m.group(1) if m else None,
                   "status": "modified", "binary": False, "added": 0, "deleted": 0, "hunks": []}
            files.append(cur)
            hunk = None
        elif cur is None:
            continue
        elif hunk is None and raw.startswith("new file mode"):
            cur["status"] = "added"
        elif hunk is None and raw.startswith("deleted file mode"):
            cur["status"] = "deleted"
        elif hunk is None and raw.startswith("rename from "):
            cur["status"], cur["old_path"] = "renamed", raw[12:]
        elif hunk is None and raw.startswith("Binary files "):
            cur["binary"] = True
        elif raw.startswith("@@"):
            m = _HUNK_RE.match(raw)
            if m:
                old, new = int(m.group(1)), int(m.group(2))
                hunk = {"header": raw, "lines": []}
                cur["hunks"].append(hunk)
        elif hunk is not None and raw[:1] in ("+", "-", " ", "\\"):
            c = raw[:1]
            if c == "+":
                hunk["lines"].append({"type": "add", "text": raw[1:], "old": None, "new": new})
                new += 1
                cur["added"] += 1
            elif c == "-":
                hunk["lines"].append({"type": "del", "text": raw[1:], "old": old, "new": None})
                old += 1
                cur["deleted"] += 1
            elif c == " ":
                hunk["lines"].append({"type": "ctx", "text": raw[1:], "old": old, "new": new})
                old += 1
                new += 1
            else:
                hunk["lines"].append({"type": "note", "text": raw[1:].strip(), "old": None, "new": None})
    return files


def _diff_result(task: str, source: str, diff: str, **extra: Any) -> Dict[str, Any]:
    files = parse_diff(diff)
    return {"task": task, "source": source, "files": files, "diff": diff,
            "added": sum(f["added"] for f in files), "deleted": sum(f["deleted"] for f in files), **extra}


def task_total(roots: List[str], task: str, recorded: "Dict[str, Any] | None" = None) -> Dict[str, Any]:
    """The task total diff of a worktree task, with per-file ``+``/``-`` and hunks (the file shape of a
    step, via ``parse_diff``). ``source`` says where it was read, in priority order: ``commit`` (the
    merge commit: the ``recorded`` one from the board, else the one found by ancestry), ``worktree``
    (merge-base..the live working tree, uncommitted and untracked files included), ``branch`` (worktree
    gone, branch kept, never merged) or ``none``. Read-only: it never writes the board."""
    st = task_git_state(roots, task, True)
    root, branch, base = st.get("root"), st["branch"], st.get("base")
    commit = None
    rec = (recorded or {}).get("commit")
    live = bool(st["exists"] and (st["dirty"] or int(st["ahead"] or 0) > 0))  # a second round after a merge
    if live:
        pass  # the live worktree overrides any recorded or inferred merge commit
    elif root and rec and _git(root, "rev-parse", "--verify", "--quiet", f"{rec}^{{commit}}") is not None:
        commit = rec
    if not commit and not live:
        commit = st.get("merge_commit")
    extra = {"state": st["state"], "branch": branch, "base": base, "path": st["path"], "commit": commit,
             "dirty": bool(st["dirty"]), "uncommitted": len(st["files"]),
             "ahead": int(st["ahead"]), "behind": int(st["behind"]), "head": st["head"]}
    if commit and root:
        # A fast-forward may include many report commits. Its tip's parent covers only the last.
        before = (recorded or {}).get("from") if commit == rec else None
        if not isinstance(before, str) or not re.fullmatch(r"[a-f0-9]{40,64}", before):
            before = (_git(root, "rev-parse", "--verify", "--quiet", f"{commit}^1") or "").strip()
        diff = _git(root, "diff", before, commit) if before else _git(root, "show", "--format=", commit)
        return _diff_result(task, "commit", diff or "", **extra)
    if st["exists"]:
        mb = (_git(st["path"], "merge-base", base, "HEAD") or "").strip() if base else ""
        now = tree(st["path"])
        diff = (_git(st["path"], "diff", "--no-color", mb, now) if mb and now else None) or ""
        return _diff_result(task, "worktree", diff, **extra)
    if root and base and st["state"] == "removed":
        return _diff_result(task, "branch", _git(root, "diff", f"{base}...{branch}") or "", **extra)
    return _diff_result(task, "none", "", **extra)


def task_diff(roots: List[str], task: str, recorded: "Dict[str, Any] | None" = None) -> Dict[str, Any]:
    """The task total diff (see ``task_total``)."""
    return task_total(roots, task, recorded)


def merge_record(roots: List[str], task: str, commit: "str | None" = None) -> Dict[str, Any]:
    """What ``blast bb merged`` writes for ``task``: ``commit`` (the given one, else the merge found
    by ancestry), ``from`` (the base before it: the commit's first parent, when it has one), ``base``
    (the checkout's branch) and ``branch``. Raises ValueError when no merge commit can be found."""
    st = task_git_state(roots, task, True)
    root, base, branch = st.get("root"), st.get("base"), st["branch"]
    if not root:
        raise ValueError("no git checkout among the project's roots")
    if commit:
        full = (_git(root, "rev-parse", "--verify", "--quiet", f"{commit}^{{commit}}") or "").strip()
        if not full:
            raise ValueError(f"{commit!r} is not a commit in {root}")
    else:
        full = st.get("merge_commit")
        if not full:
            raise ValueError(f"no merge of {branch} into {base} found in {root}; pass --commit SHA")
    parent = (_git(root, "rev-parse", "--verify", "--quiet", f"{full}^1") or "").strip()
    return {"commit": full, "from": parent or None, "base": base, "branch": branch}


def _run_git(cwd: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True)


def _lock_target(roots: List[str], task: str, worktree: bool) -> Optional[str]:
    """The checkout ``commit_task`` / ``merge_task`` work in, which they lock; None without a git root. A
    task's worktree is named also before it is there, so that one made meanwhile is already locked. Found
    without reading the index: a plain ``git status`` rewrites it, which must wait for the lock."""
    git_roots = [r for r in (Path(x).expanduser().resolve() for x in roots)
                 if r.is_dir() and _git(str(r), "rev-parse", "--show-toplevel")]
    if not worktree:
        return str(git_roots[0]) if git_roots else None
    paths = [worktree_path(str(r), task) for r in git_roots]
    return str(next((p for p in paths if p.is_dir()), paths[0])) if paths else None


def _locked_roots(roots: List[str], task: str, worktree: bool, locked: Optional[str]) -> List[str]:
    """The one root of the ``locked`` checkout, so that nothing under the lock can look at another one.
    Refused, before anything reads an index, when ``_lock_target`` now names another checkout."""
    if _lock_target(roots, task, worktree) != locked:
        raise ValueError(f"the checkout of {task} changed while it was being locked; try again")
    if locked is None:
        return roots
    return [str(Path(locked).parents[1]) if worktree else locked]  # <root>/.worktrees/<task>


def commit_task(roots: List[str], task: str, worktree: bool, message: str, *,
                home: Optional[Path] = None) -> Dict[str, Any]:
    """Stage all changes and commit in ``task``'s checkout (its worktree if ``worktree``, else the
    project's git root). Raises ValueError on clean tree, missing checkout, git failure, or while
    Buddy writes in the tree: the lock is shared, so an agent may commit from within its own run."""
    cwd = _lock_target(roots, task, worktree)
    with cwd_tree_lock(home, cwd, exclusive=False) if cwd else nullcontext():
        return _commit_task_unlocked(roots, task, worktree, message, cwd)


def _commit_task_unlocked(roots: List[str], task: str, worktree: bool, message: str,
                          locked: Optional[str]) -> Dict[str, Any]:
    msg = str(message or "").strip()
    if not msg:
        raise ValueError("commit message is required")
    roots = _locked_roots(roots, task, worktree, locked)
    st = task_git_state(roots, task, worktree)
    cwd = st.get("path")
    if not cwd or not st.get("exists"):
        raise ValueError(f"worktree for {task} does not exist" if worktree else "no git checkout among the project's roots")
    if not _status_files(cwd):
        raise ValueError("nothing to commit (working tree is clean)")
    add = _run_git(cwd, "add", "-A")
    if add.returncode != 0:
        raise ValueError(f"git add failed: {(add.stderr or add.stdout).strip()}")
    com = _run_git(cwd, "commit", "-m", msg)
    if com.returncode != 0:
        raise ValueError(f"git commit failed: {(com.stderr or com.stdout).strip()}")
    sha = (_git(cwd, "rev-parse", "HEAD") or "").strip()
    branch = (_git(cwd, "rev-parse", "--abbrev-ref", "HEAD") or "").strip() or st.get("branch")
    return {"commit": sha, "branch": branch, "cwd": cwd, "message": msg}


def merge_task(roots: List[str], task: str, worktree: bool, *, commit_message: Optional[str] = None,
               remove_worktree: bool = True, home: Optional[Path] = None) -> Dict[str, Any]:
    """Merge ``blast/<task>`` into the main checkout's current branch. If the worktree has
    uncommitted changes and ``commit_message`` is given, commits them first. Refuses if the main
    checkout is dirty; aborts cleanly on merge conflict. Returns ``merge_record`` fields plus
    ``worktree_removed`` and optional ``committed`` sha. The worktree's lock is held shared for the whole merge: refused while Buddy writes there."""
    cwd = _lock_target(roots, task, True) if worktree else None
    with cwd_tree_lock(home, cwd, exclusive=False) if cwd else nullcontext():
        return _merge_task_unlocked(roots, task, worktree, commit_message=commit_message,
                                    remove_worktree=remove_worktree, locked=cwd)


def _merge_task_unlocked(roots: List[str], task: str, worktree: bool, *, commit_message: Optional[str],
                         remove_worktree: bool, locked: Optional[str]) -> Dict[str, Any]:
    if not worktree:
        raise ValueError("only worktree tasks have a branch to merge")
    roots = _locked_roots(roots, task, True, locked)
    st = task_git_state(roots, task, True)
    root, base, branch = st.get("root"), st.get("base"), st.get("branch")
    if not root or not base or not branch:
        raise ValueError("no git checkout among the project's roots")
    if _status_files(root):
        raise ValueError(f"main checkout ({base}) has uncommitted changes; commit or stash them before merging")
    committed = None
    if st.get("exists") and st.get("path") and _status_files(st["path"]):
        if not commit_message:
            raise ValueError(f"worktree for {task} has uncommitted changes; commit them first or pass a message")
        committed = _commit_task_unlocked(roots, task, True, commit_message, locked)["commit"]
    # Verify the branch exists and has something to merge
    if _run_git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
        raise ValueError(f"branch {branch!r} does not exist in {root}")
    before = head(root)
    m = _run_git(root, "merge", branch, "-m", f"Merge {branch}")
    if m.returncode != 0:
        _run_git(root, "merge", "--abort")
        raise ValueError(f"merge conflict merging {branch} into {base}: {(m.stderr or m.stdout).strip()}")
    head_sha = (_git(root, "rev-parse", "HEAD") or "").strip()
    rec = merge_record(roots, task, commit=head_sha)
    if before and before != head_sha:
        rec["from"] = before
    wt_removed = False
    if remove_worktree and st.get("exists") and st.get("path"):
        rm = _run_git(root, "worktree", "remove", st["path"])
        wt_removed = rm.returncode == 0
    return {**rec, "worktree_removed": wt_removed, "committed": committed}
