"""The two locks on a working tree.

The write lock a waiting writer keeps (docs/design/form-role-fields.md §3.5): pure functions over a
task's folded items; the writer gate (same task) and the scheduler (other tasks on the same cwd) defer
writers with them. And ``cwd_tree_lock``, a file lock between processes (docs/design/buddy-pipeline.md
§3.2): agent runs and commit/merge share a tree, Buddy's document writes need it alone."""
from __future__ import annotations

import fcntl
import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, List, Mapping, Optional, Set, Tuple

from .delegation import Items, container_of, delegate_key, pending_fields
from .items import (BLOCKED_STATE, DONE, DROPPED, HUMAN_ROLE, OPEN, RUNNING, STAGED, blocked_delegates, is_halted,
                    is_planned_item, route_targets, stored_state)
from ..setup.projects import default_home


class CwdLocked(ValueError):
    """Another process holds the working tree."""


def _cwd_lock_file(home: Optional[Path], cwd: str) -> Path:
    root = Path(home) if home is not None else default_home()
    return root / "locks" / f"cwd-tree-{hashlib.sha1(os.path.realpath(cwd).encode()).hexdigest()}.lock"


@contextmanager
def cwd_tree_lock(home: Optional[Path], cwd: str, *, exclusive: bool) -> Iterator[None]:
    """Hold the tree at ``cwd``, shared or exclusive, without waiting: ``CwdLocked`` when it is taken.
    A second exclusive take in one process is refused like another process's."""
    path = _cwd_lock_file(home, cwd)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:  # closing it releases the lock
        try:
            fcntl.flock(fh, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CwdLocked(f"the working tree {cwd} is in use by another process (an agent run, "
                            f"or Buddy writing documents); try again later") from None
        yield


def is_cwd_exclusively_locked(home: Path, cwd: str) -> bool:
    try:
        with cwd_tree_lock(home, cwd, exclusive=False):
            return False
    except CwdLocked:
        return True


def _under(items: Items, key: str, scope: str) -> bool:
    """``key`` is ``scope`` or somewhere below it."""
    seen: Set[str] = set()
    while key and key not in seen:
        if key == scope:
            return True
        seen.add(key)
        key = (items.get(key) or {}).get("parent")
    return False


def _can_progress(items: Items, key: str, halt_rules: Any, seen: Set[str]) -> bool:
    """Item ``key`` is unsettled work that gets on without a person or the director: an open or
    running agent item whose ``after`` and own waits can too. A ``human``, ``staged``, ``blocked`` or
    settled item cannot, so nothing holds the tree for it."""
    it = items.get(key) or {}
    if it.get("role") == HUMAN_ROLE or key in seen or stored_state(it) not in (OPEN, RUNNING):
        return False
    if stored_state(it) == RUNNING:
        return True
    seen = seen | {key}
    for a in it.get("after") or ():
        dep = items.get(a) or {}
        if stored_state(dep) == DONE:
            if is_halted(dep, halt_rules) and key not in route_targets(dep.get("next_chosen")):
                return False
        elif not (dep.get("delegating") and dep.get("parent") == it.get("parent") and container_of(items, a)):
            if not _can_progress(items, a, halt_rules, seen):
                return False
    if it.get("delegating") and not blocked_delegates(items, key):
        return _awaits(items, key, halt_rules, seen)
    if it.get("yielding"):
        kids = [k for k, c in items.items()
                if c.get("parent") == key and stored_state(c) not in (DONE, DROPPED, BLOCKED_STATE, STAGED)]
        return not kids or any(_can_progress(items, k, halt_rules, seen) for k in kids)  # none: it resumes
    return True


def _awaits(items: Items, key: str, halt_rules: Any, seen: Set[str]) -> bool:
    """Item ``key``, delegating or yielding, still has agent work under way that it waits for."""
    it = items[key]
    seen = seen | {key}
    if it.get("yielding") and any(c.get("parent") == key and _can_progress(items, k, halt_rules, seen)
                                  for k, c in items.items()):
        return True
    if not it.get("delegating") or blocked_delegates(items, key):
        return False
    container = container_of(items, key)
    for name in pending_fields(it.get("form_values")):
        helper = delegate_key(items, key, name)
        if _can_progress(items, helper, halt_rules, seen):
            return True
        # the delegate is not open yet: the container's barrier
        if container and stored_state(items.get(helper) or {}) not in (OPEN, RUNNING) and any(
                c.get("parent") == container and is_planned_item(items, c) and not c.get("delegating")
                and _can_progress(items, k, halt_rules, seen) for k, c in items.items()):
            return True
    return False


def write_holds(items: Items, writes: Callable[[Optional[str]], bool],
                halt_rules: Any = None) -> List[Tuple[str, str]]:
    """``(holder, scope)`` of every writing item that keeps the working tree while it waits: it is
    delegating or yielding and something other than a person is still to settle. ``scope`` (its
    container, else itself) is the work it waits for: items under it may still write."""
    return [(k, container_of(items, k) or k) for k, it in items.items()
            if (it.get("delegating") or it.get("yielding")) and writes(it.get("role"))
            and stored_state(it) in (OPEN, RUNNING) and _awaits(items, k, halt_rules, set())]


def held_by(items: Items, holds: Iterable[Tuple[str, str]], key: str) -> Optional[str]:
    """The holder that keeps writing item ``key`` of the same task off the tree, or None."""
    return next((holder for holder, scope in holds if not _under(items, key, scope)), None)
