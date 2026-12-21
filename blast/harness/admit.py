"""Admission: may this item run now?

``core.items.ready`` says what could run. Admission gates say whether it may, one small check
each: ``gate(item, task_state, running) -> Verdict``. The first gate that does not allow decides.

``allow``  run it.
``defer``  not now (throttle, budget); the work stays and is tried again on a later scan.
``skip``   not an admission question: the item is not ready, nothing is written.
``deny``   never as it stands; the item is blocked with the reason.

Gates read only their arguments. Reserving capacity (``Slots``) is not a gate: it takes a lease,
so the scheduler does it after admission.
"""
from __future__ import annotations

import re

from dataclasses import dataclass
from typing import Any, Callable, Dict, FrozenSet, Mapping, Optional, Sequence

from ..agents.limits import DEFAULT_MAX_ATTEMPTS
from ..agents.runner import RUN_RESULT_MAX_CHARS
from ..core.items import (HUMAN_ROLE, Item, RoleTraits, comment_due, comment_responder, folded, held, items_of,
                          over_budget, open_reply, ready, yield_return,
                          handoff_return)
from ..core.common import error_title
from ..core.worktree_lock import held_by, write_holds
from ..core.runs import pair_runs
from ..core import gittree as _gittree
from .scheduling import Throttle

ALLOW, DEFER, DENY, SKIP = "allow", "defer", "deny", "skip"

Task = Dict[str, Any]


@dataclass(frozen=True)
class Verdict:
    kind: str
    reason: Optional[str] = None

    @property
    def allowed(self) -> bool:
        return self.kind == ALLOW


ALLOWED = Verdict(ALLOW)


def defer(reason: str) -> Verdict:
    return Verdict(DEFER, reason)


def deny(reason: str) -> Verdict:
    return Verdict(DENY, reason)


def skip(reason: str) -> Verdict:
    return Verdict(SKIP, reason)


ItemGate = Callable[[Item, Task, FrozenSet[str]], Verdict]  # (item, task, running item keys) -> Verdict


# -- gates on work items ---------------------------------------------------------------------
# docs/design/work-items.md (Gate verdicts). ``running`` is the set of running item keys.

def role_traits(specs: Mapping[str, Any]) -> Dict[str, RoleTraits]:
    """The role -> RoleTraits mapping core's ``validate_add`` / ``report_item`` take, from a
    mapping of RoleSpecs (``writes``, ``directs``, ``model``). ``human`` is always included:
    not a director, not a writer."""
    out = {name: RoleTraits(directs=getattr(spec, "directs", None), writes=bool(getattr(spec, "writes", False)),
                           freeze_diff=bool(getattr(spec, "freeze_diff", False)))
           for name, spec in specs.items()}
    out.setdefault(HUMAN_ROLE, RoleTraits())
    return out


_BORDER_ONLY = re.compile(r"^[\s\u2500-\u257f+\-|=_*]*$")  # box-drawing / ascii border lines


def _meaningful_lines(result: str) -> list:
    """Non-empty lines of a run's output without banner borders (``╭─ ╮``, ``│ ... │`` rows keep
    their text out: a banner row is dropped with its box)."""
    out = []
    for ln in result.splitlines():
        ln = ln.strip()
        if not ln or _BORDER_ONLY.match(ln):
            continue
        if ln[0] in "\u256d\u2570\u2502" or ln.startswith(("+-", "| ")) and ln.endswith(("+", "|")):
            continue  # a blast wrap banner row
        out.append(ln)
    return out


_ERROR_START = re.compile(r"^(API Error|Error|error|[A-Z]\w*Error|fatal|panic)\b[:\s]")


def _error_line(result: str) -> str:
    """The line of a run's output that names the failure ("API Error: 502 ..."), in this order: the
    last line that starts with an error marker (``API Error:``, ``Error:``, ``ValueError:``, ``fatal``,
    ``panic``), else the last line that says "error", else the last meaningful line. Border-only and
    banner lines never count."""
    lines = _meaningful_lines(result)
    for ln in reversed(lines):
        if _ERROR_START.match(ln):
            return ln[:300]
    for ln in reversed(lines):
        if "error" in ln.lower():
            return ln[:300]
    return lines[-1][:300] if lines else ""


def failed_item_reason(entries: Sequence[Mapping[str, Any]], key: str, attempts: Optional[int] = None) -> str:
    """Why an item ran out of retries, as summary text (docs/design/blocked-item-report.md §1.2): the
    error itself as a title that fits (``error_title``), then the attempt count, then the last run's
    output when it recorded any. A run with no output falls back to ``Retries exhausted (<outcome>)``.
    ``attempts`` is the item's count since its last RETRY (default: its finished runs)."""
    runs = [r for r in pair_runs(entries, item=key) if r["finish_idx"] is not None]
    n = len(runs) if attempts is None else attempts
    count = f"Retries exhausted after {n} attempt{'s' if n != 1 else ''}"
    for run in reversed(runs):
        finished = run["finished"] or {}
        data = finished.get("data") or {}
        result = data.get("result")
        detail = _error_line(result) if isinstance(result, str) else ""
        body = "\n".join(_meaningful_lines(result)) if isinstance(result, str) else ""
        if detail:
            head = f"{error_title(detail)}\n{count}"
        else:
            tags = [str(t) for t in (finished.get("outcome"), data.get("subtype")) if t]
            tags = ", ".join(dict.fromkeys(tags))
            head = f"Retries exhausted ({tags})" if tags else "Retries exhausted"
            head += f"\n{count}" if tags else f"; last run ended without an outcome\n{count}"
        if body:
            return f"{head}\nlast run output:\n{body[:RUN_RESULT_MAX_CHARS]}"
        return head
    return "Retries exhausted; no AGENT_FINISHED output was recorded."


MCP_POLICY_HINT = "Copilot 被组织策略禁用 MCP，重试无效：换用 Claude 或 Codex，例如 `blast set --project --model reviewer=opus`。"


def mcp_policy_blocked(entries: Sequence[Mapping[str, Any]], key: str) -> bool:
    """Whether the item's latest finished run since its last RETRY ended ``mcp_policy_blocked``."""
    last_retry = max((i for i, e in enumerate(entries) if e.get("action") == "RETRY" and e.get("item") == key),
                     default=-1)
    runs = [r for r in pair_runs(entries, item=key) if r["finish_idx"] is not None and r["finish_idx"] > last_retry]
    return bool(runs) and ((runs[-1]["finished"] or {}).get("data") or {}).get("subtype") == "mcp_policy_blocked"


def deps_gate_for(director_roles: Any = None, halt_rules: Any = None) -> ItemGate:
    """``deps_gate`` with fleet-specific director roles and halt rules."""
    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        kw: Dict[str, Any] = {}
        if director_roles is not None:
            kw["director_roles"] = director_roles
        if halt_rules is not None:
            kw["halt_rules"] = halt_rules
        if any(it.key == item.key for it in ready(t, running, **kw)):
            return ALLOWED
        return skip("not ready")
    return gate


def deps_gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
    """Skip an item that is not ready (waiting, blocked, done, held, over budget ...)."""
    if any(it.key == item.key for it in ready(t, running)):
        return ALLOWED
    return skip("not ready")


def writer_gate(roles: Mapping[str, Any], halt_rules: Any = None) -> ItemGate:
    """Defer a writing item while another writing item is running, or keeps the tree while it
    waits for its delegate or yield children (``core.worktree_lock``). ``roles`` maps role to
    RoleTraits or RoleSpec (anything with ``writes``)."""
    def writes(role: Optional[str]) -> bool:
        return bool(getattr(roles.get(role), "writes", False))

    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        if not writes(item.role):
            return ALLOWED
        items = items_of(t.get("entries") or [])
        for key in running:
            other = items.get(key)
            if key != item.key and other is not None and writes(other.role):
                return defer(f"writer {key} is running")
        state = folded(t)
        holder = held_by(state, write_holds(state, writes, halt_rules), item.key)
        if holder is not None:
            return defer(f"writer {holder} holds the working tree while it waits")
        return ALLOWED

    return gate


def _session_role(items: Mapping[str, Item], entries: Sequence[Mapping[str, Any]], key: str,
                  default: Optional[str] = None) -> Optional[str]:
    """The role whose session a run of item ``key`` resumes: a question's comment turn runs in the
    role that answers it (``comment_responder``: the asker's, else ``default``), any other item in
    its own."""
    it = items.get(key)
    if it is None:
        return None
    return comment_responder(entries, key, default) if it.role == HUMAN_ROLE else it.role


def session_gate_for(default_role: Optional[str] = None) -> ItemGate:
    """``session_gate`` with ``default_role`` answering questions that have no asking item (the
    scheduler's directing role)."""
    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        entries = t.get("entries") or []
        items = items_of(entries)
        comment = item.role == HUMAN_ROLE
        role = _session_role(items, entries, item.key, default_role) if comment else item.role
        if role is None:
            return ALLOWED
        for key in running:
            other = items.get(key)
            if key == item.key or other is None or (not comment and other.role != HUMAN_ROLE):
                continue  # a normal run is held back only by a comment turn
            if _session_role(items, entries, key, default_role) == role:
                what = "comment turn" if other.role == HUMAN_ROLE else "run"
                return defer(f"{role} {what} on {key} is running")
        return ALLOWED

    return gate


session_gate = session_gate_for()
session_gate.__doc__ = """Defer an item while a comment turn in its role is running on the task: the turn
    resumes a session of that role (a planner's is shared by the task's planner items), and two
    processes must never resume one session at once. For a question (a ``human`` item: its comment
    turn), defer while any run in the answering role is running on the task, another comment turn
    included. Runs with no item are the scheduler's concern (it checks the board)."""


def comment_due_gate_for(default_role: Optional[str] = None) -> ItemGate:
    """Skip a question with no comment turn due (``core.items.comment_due``)."""
    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        return ALLOWED if comment_due(t, item.key, running, default_role) else skip("no comment turn due")
    return gate


def comment_task_gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
    """Skip a comment turn while the task is held; defer it while the task's own budget is spent
    (``core.items.over_budget``): a comment turn spends the task budget like any run."""
    if held(t):
        return skip("task is held")
    if over_budget(t):
        return defer("task budget spent")
    return ALLOWED


def comment_gates(default_role: Optional[str] = None) -> Sequence[ItemGate]:
    """The deterministic gates of a comment turn on a question, in order: due, task, session.
    ``default_role`` answers a question with no asking item. No retry gate: a comment turn is never
    an attempt. The scheduler appends throttle and budget."""
    return (comment_due_gate_for(default_role), comment_task_gate, session_gate_for(default_role))


def item_retry_gate(default_attempts: Optional[Callable[[], Optional[int]]] = None) -> ItemGate:
    """Deny an item whose attempts since its last RETRY reached its limit: the task's own
    ``max_attempts`` if set, else the server's default ``default_attempts()`` (``settings.json``) if set,
    else the item's own. A pending reply is allowed whatever the count: its turn is not an attempt."""

    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        entries = t.get("entries") or []
        limit = t.get("max_attempts") or (default_attempts() if default_attempts else None) or item.max_attempts
        fit = folded(t).get(item.key) or {}
        # a reply the next run must read is its turn, not an attempt: allow it whatever the count, until a
        # run of the item has started since (``pending_reply``: the stored ``reply`` with no run after it)
        # a resume after a yield is no attempt either (``yield_return``)
        attempts = int(fit.get("attempts") or 0)
        if mcp_policy_blocked(entries, item.key):  # no retry can fix an organisation policy
            return deny(failed_item_reason(entries, item.key, attempts) + "\n" + MCP_POLICY_HINT)
        if (attempts >= limit and open_reply(t, item.key, pending_only=True) is None and yield_return(t, item.key) is None
                and handoff_return(t, item.key) is None):
            return deny(failed_item_reason(entries, item.key, attempts))
        return ALLOWED

    return gate


def item_roles_gate(roles: Any) -> ItemGate:
    """Deny an item whose role has no agent."""
    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        return ALLOWED if item.role in roles else deny(f"no agent for {item.role}")
    return gate


def item_throttle_gate(throttle: Throttle) -> ItemGate:
    """Defer everything while the billing backoff is open."""
    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        return ALLOWED if throttle.is_open() else defer("billing backoff")
    return gate


def item_budget_gate(cap_usd: Callable[[], Optional[float]], spent_usd: Callable[[], float]) -> ItemGate:
    """Defer everything once spending has reached the cap (``cap_usd()`` None: no cap)."""
    def gate(item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
        cap = cap_usd()
        if cap is not None and spent_usd() >= cap:
            return defer(f"budget ${cap:.2f} spent")
        return ALLOWED

    return gate


def dirty_tree_verdict(cwd: str, item_key: str, task_state: Task, writes: Callable[[Optional[str]], bool]) -> Verdict:
    """Check whether ``cwd`` is dirty with uncommitted changes that do NOT belong to ``item_key``.

    Returns ``ALLOWED`` when:
    - the working tree hash equals the HEAD tree hash (clean), OR
    - the git state cannot be read (fail open: let the later report_commit check catch it), OR
    - an active (unfinished) run on this worktree has ``base_tree == head_tree``, meaning a live
      writer owns the uncommitted changes (``writer_gate`` handles serialisation; this guard
      does not duplicate that path).

    Returns ``deny(reason)`` when the tree is dirty **and** no active run holds it — i.e., the
    uncommitted changes are orphaned (the owning run crashed/was killed without committing or
    yielding), and a new writer would inherit dirt it cannot attribute.

    This mirrors the ``_cas_prepare`` check in ``report_commit`` (line "the run started with
    uncommitted changes") but fires at admission time so the item is BLOCKED early instead of
    failing after burning a full agent run.

    Only writer roles are checked (``writes(item.role)`` must be True at the call site).
    """
    working_tree = _gittree.tree(cwd)
    if working_tree is None:
        return ALLOWED  # cannot read tree; let report_commit handle it
    head_sha = _gittree.head(cwd)
    if head_sha is None:
        return ALLOWED  # no HEAD; not a worktree task
    head_tree = _gittree._git(cwd, "rev-parse", f"{head_sha}^{{tree}}")
    if head_tree is None:
        return ALLOWED  # git unavailable
    head_tree = head_tree.strip()
    if working_tree == head_tree:
        return ALLOWED  # clean

    # Dirty. Check if any ACTIVE (unfinished) run on this cwd owns the uncommitted changes.
    # An active run owns the dirt when its base_tree == head_tree (it started from current HEAD
    # and left its in-progress changes uncommitted — this is handled by writer_gate serialisation).
    entries = task_state.get("entries") or []
    for run in pair_runs(entries):
        s = run["started"]
        if run["finished"] is not None:
            continue  # finished run cannot own current uncommitted changes
        if s.get("cwd") != cwd:
            continue
        if not writes(s.get("role")):
            continue
        if s.get("base_tree") == head_tree:
            # A live writer run started from current HEAD owns this dirt.
            # writer_gate serialises writers; this guard does not block.
            return ALLOWED

    # No live writer run owns the dirt — it is orphaned uncommitted changes.
    return deny(
        "worktree has uncommitted changes not owned by any active writer run; "
        "reconcile the worktree before starting a new writer"
    )


def run_item_gates(gates: Sequence[ItemGate], item: Item, t: Task, running: FrozenSet[str]) -> Verdict:
    """The first verdict that is not allow, else allow."""
    for gate in gates:
        verdict = gate(item, t, running)
        if not verdict.allowed:
            return verdict
    return ALLOWED


def item_gates(roles: Mapping[str, Any], agents: Any = None,
               default_attempts: Optional[Callable[[], Optional[int]]] = None,
               default_role: Optional[str] = None, *,
               director_roles: Any = None, halt_rules: Any = None) -> Sequence[ItemGate]:
    """The deterministic item gates in order: deps, roles, retry, writer, session. ``roles`` maps
    role to RoleSpec/RoleTraits (for ``writes``); ``agents`` is the roles that have an agent
    (default: the keys of ``roles``); ``default_attempts`` gives the server's attempt limit (None: each item's own); ``default_role``
    answers questions with no asking item (for the session gate). The scheduler appends throttle
    and budget."""
    gate = session_gate if default_role is None else session_gate_for(default_role)
    dg = deps_gate if (director_roles is None and halt_rules is None) else deps_gate_for(director_roles, halt_rules)
    return (dg, item_roles_gate(roles if agents is None else agents),
            item_retry_gate(default_attempts), writer_gate(roles, halt_rules), gate)
