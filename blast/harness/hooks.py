"""Stop hooks for agent runs: ``python -m blast.agents hook-stop ROLE``.

Each blocks a run's stop once (Claude Code sets ``stop_hook_active`` on the retry) while
the run still owes the board something, and never raises: a hook that fails lets the
run stop, and the board's own rules (retries, the task handler) pick it up from there.

    item run (``$BLAST_ITEM`` set), any role: the item has no REPORT, no BLOCKED and no YIELD
    no item: nothing is owed
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Mapping, Optional

from ..agents import EXPLORER, PLANNER
from ..agents.traits import default_role_traits
from ..core import BlastEngine, delegation, gittree
from ..core.forms import RESERVED_FIELDS
from ..core.items import HUMAN_ROLE, RoleTraits, blocked_delegates, folded, in_comment_turn, items_of, report_schema, stored_state


def _input(stdin) -> Dict[str, Any]:
    try:
        data = json.load(stdin or sys.stdin)
    except (ValueError, OSError):
        return {}
    return data if isinstance(data, dict) else {}


def _yielded(t: Dict[str, Any], key: str) -> bool:
    """The item yielded in its current run: its stored ``yielding`` is set (a YIELD no run has
    resumed from yet), with a child that is not done or dropped."""
    items = folded(t)
    if not (items.get(key) or {}).get("yielding"):
        return False
    return any(v.get("parent") == key and stored_state(v) not in ("done", "dropped") for v in items.values())


def _report_command(item: Any, templates: Optional[Mapping[str, Any]] = None) -> str:
    """The ``blast bb report --form -`` document the item owes, with its required agent fields (from its
    resolved schema)."""
    from ..agents.prompting import doc_example
    try:
        fields = report_schema(item, templates) or ()
    except ValueError:
        fields = ()
    return "\n".join(doc_example([f.to_dict() for f in fields
                                  if f.fill == "output" and f.required and f.name not in RESERVED_FIELDS
                                  and not (f.is_locked and f.value not in (None, "", []))]))


def _frozen_note(t: Dict[str, Any], key: str, roles: Mapping[str, RoleTraits]) -> str:
    """A reminder when the item's working tree changed a file a ``freeze_diff`` item froze: its REPORT
    would be refused (``BlackboardMixin._check_frozen``)."""
    try:
        items, entries = folded(t), t.get("entries") or []
        if not delegation.frozen_for(items, entries, key, roles):
            return ""
        _, started = delegation.run_start(entries, key)
        cwd = (started or {}).get("cwd")
        cur = gittree.tree(cwd) if cwd and os.path.isdir(cwd) else None
        changes = delegation.frozen_changes(items, entries, key, roles, cur, cwd)
        return "\n" + delegation.frozen_message(key, changes) if changes else ""
    except Exception:  # noqa: BLE001 - a hint only
        return ""


def item_owed(t: Dict[str, Any], task: str, key: str,
              roles: Optional[Mapping[str, RoleTraits]] = None,
              templates: Optional[Mapping[str, Any]] = None) -> Optional[str]:
    """Why the run of item ``key`` on ``task`` may not stop yet, or None: the task is open and
    the item has neither a REPORT, a BLOCKED nor a YIELD (and was not dropped). A ``human`` item owes
    nothing: it only ever runs comment turns, which answer a person and change nothing on the board."""
    if t["run"] == "closed":
        return None
    item = items_of(t.get("entries") or []).get(key)
    fit = folded(t).get(key) or {}
    if fit.get("run") and any(r.get("action") == "STALE_REPORT" and r.get("started") == fit["run"]
                              for r in reversed(t.get("entries") or ())):
        return None  # The old run has answered. Only a new run may settle the current decision.
    if item is not None and _yielded(t, key):
        return None  # yielded: it waits for its children and resumes with their forms
    if fit.get("delegating") and not blocked_delegates(folded(t), key):
        return None  # reported: a role field waits for its delegate
    if (item is None or item.role == HUMAN_ROLE or stored_state(fit) in ("done", "blocked", "dropped")
            ):
        return None  # done, blocked or dropped
    traits = (roles if roles is not None else default_role_traits()).get(item.role)
    if traits is not None and traits.directs:
        ends = ("`blast bb report --summary \"TITLE\" [--point \"...\"]` with `--items '[...]'`, `--retry KEY` or "
                "`--close STATUS` (or `blast bb report --blocked \"...\"` if you cannot decide)")
        if item.final or fit.get("final"):
            ends = '`blast bb report --summary "TITLE" --close BUDGET_LIMITED`'
        elif (item.why or {}).get("kind") == "message" or (fit.get("reply") and not fit.get("queued")):
            ends += ". A summary-only REPORT is valid when answering a person"
    else:
        ends = ("the report below when its success criterion is met (the diff is recorded for you), or "
                "`blast bb yield` (or `blast bb ask \"...\"` for a person) when the form needs other results first, or "
                "`blast bb report --blocked \"...\"` when it cannot be met.\n" + _report_command(item, templates))
        return (f"{task} item {key!r} has no REPORT, no BLOCKED and no YIELD. End it with {ends}"
                + _frozen_note(t, key, roles if roles is not None else default_role_traits()))
    return f"{task} item {key!r} has no REPORT, no BLOCKED and no YIELD. End it with {ends}."


def hook_stop(role: str, stdin=None, env=None) -> Optional[str]:
    """The block JSON for ``role``'s Stop hook, or None to let it stop."""
    env = env if env is not None else os.environ
    data = _input(stdin)
    if data.get("stop_hook_active"):
        return None
    task = env.get("BLAST_TASK")
    if not task:
        return None
    try:
        item = env.get("BLAST_ITEM")
        if not item or in_comment_turn(env):
            return None
        from ..agents.gateway import SOCKET, TOKEN, call_gateway
        if SOCKET in env or TOKEN in env:
            owed = call_gateway(env, dict(op="hook_stop", project=env["BLAST_PROJECT"],
                                          task=task, item=item, run=env["BLAST_RUN_ID"]))
        else:
            eng = BlastEngine(root_dir=env.get("BLAST_HOME"), project=env.get("BLAST_PROJECT"))
            try:
                t = eng.get_blackboard_state(task)
            except KeyError:
                return None
            fleet = eng.fleet()
            owed = item_owed(t, task, item, roles=fleet.role_traits(), templates=fleet.templates())
        if not owed:
            return None
        return json.dumps({"decision": "block",
                           "reason": f"blast {role}: end item {item} before stopping.\n{owed}"})
    except Exception as e:  # noqa: BLE001 - hooks fail open
        print(f"blast {role} hook: {e}", file=sys.stderr)
        return None


__all__ = ["hook_stop", "item_owed", "EXPLORER", "PLANNER"]
