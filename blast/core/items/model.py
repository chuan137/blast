"""model — data types, constants, and role definitions for work items."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Dict, FrozenSet, Iterable, Literal, Mapping, Optional, Sequence, Set, Tuple

from ..common import AGENT_FINISHED, AGENT_STARTED, ITEM_UPDATED, item_headline, legacy_item_prompt
from ..forms import FormSpec

ITEM, DROP, RETRY, REPORT, BLOCKED = "ITEM", "DROP", "RETRY", "REPORT", "BLOCKED"
DELEGATE, YIELD, HUMAN_REPLY, WAKE = "DELEGATE", "YIELD", "HUMAN_REPLY", "WAKE"
FLOW, FLOW_LOOP = "FLOW", "FLOW_LOOP"
STAGED, OPEN, RUNNING, BLOCKED_STATE, DONE, DROPPED = "staged", "open", "running", "blocked", "done", "dropped"
STORED_STATES = (STAGED, OPEN, RUNNING, DONE, BLOCKED_STATE, DROPPED)
STATE_FIELDS = (
    "state", "attempts", "turns", "cost_usd", "session", "run", "reply", "queued", "result", "declined",
    "block", "resolved", "comment", "comment_seen", "comment_run", "comment_failed", "staged", "yields",
    "form_values", "next_chosen", "wake", "final", "yielding", "delegating", "delegated_for", "handoff", "rounds",
    "review_state",
)
ITEM_ACTIONS = frozenset({
    ITEM, REPORT, YIELD, BLOCKED, HUMAN_REPLY, RETRY, DROP, AGENT_STARTED, AGENT_FINISHED, WAKE, DELEGATE,
    FLOW_LOOP,
})
_YIELDING_CAUSES = frozenset({YIELD, AGENT_STARTED, REPORT, BLOCKED, WAKE, DROP})

DIRECTOR_ROLES, HUMAN_ROLE, DEFAULT_MAX_ATTEMPTS = ("planner",), "human", 3
AUTO_TAG, CLOSED = "auto", ("RESOLVED", "ABANDONED", "BUDGET_LIMITED")
DEFAULT_HARNESS_AUTHOR, DEFAULT_MAX_COST_USD = "blast", 5.0
CODEX_MODEL, COPILOT_MODEL, PLAN_ROLES_ENV = "codex", "copilot", "BLAST_PLAN_ROLES"
EARLIER_REPLIES = 5

ItemState = Literal["done", "dropped", "blocked", "running", "ready", "waiting", "staged"]
WhyKind = Literal["over_budget", "stuck", "drained", "start"]
Entries = Sequence[Dict[str, Any]]
ItemFields = Dict[str, Any]


class ItemRejected(ValueError):
    """An ``add`` or transition that breaks work-item rules."""


@dataclass(frozen=True)
class _ItemFields:
    """Canonical declaration shared by the constructor and dataclasses.replace."""
    key: str
    input_prompt: str
    role: Optional[str]
    model: Optional[str] = None
    after: Tuple[str, ...] = ()
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    final: bool = False
    group: Optional[str] = None
    by: Optional[str] = None
    under: Optional[str] = None
    parent: Optional[str] = None
    next: Any = None
    template: Optional[str] = None
    template_diff: Optional[Dict[str, Any]] = None
    input_form: Optional[Dict[str, Any]] = None
    output_form: Optional[Dict[str, Any]] = None
    staged: bool = False
    flow_id: Optional[str] = None
    isolation: Optional[str] = None  # None: not said; none | srt: asked for by the item, whatever its model is
    refs: Tuple[Dict[str, str], ...] = field(default=(), compare=False)
    why: Optional[Dict[str, Any]] = field(default=None, compare=False)


class Item(_ItemFields):
    """One canonical work item. Legacy constructor and log inputs are folded only at this boundary."""
    def __init__(self, key: str, title: Optional[str] = None, role: Optional[str] = None, *,
                 input_prompt: Optional[str] = None, goal: str = "", constraints: Sequence[str] = (),
                 form: Optional[Dict[str, Any]] = None, input_form: Optional[Dict[str, Any]] = None,
                 output_form: Optional[Dict[str, Any]] = None, **fields: Any):
        if title is not None or goal or constraints:
            if not isinstance(title or "", str) or not isinstance(goal, str):
                raise ItemRejected(f"item {key!r}: title and goal must be text")
            legacy = legacy_item_prompt(title or "", goal, constraints)
            if input_prompt is not None and input_prompt != legacy:
                raise ItemRejected(f"item {key!r}: input_prompt conflicts with title, goal or constraints")
            input_prompt = legacy
        if form is not None:
            split = FormSpec.parse(fields.get("template"), fields.get("template_diff"), form, role=role).split()
            if (input_form is not None or output_form is not None) and (
                FormSpec.combine(input_form, output_form) != FormSpec.combine(*split)
            ):
                raise ItemRejected(f"item {key!r}: form conflicts with input_form or output_form")
            input_form, output_form = split
        super().__init__(key=key, role=role, input_prompt=input_prompt or "",
                         input_form=input_form, output_form=output_form, **fields)

    @property
    def title(self) -> str:
        return item_headline(self.input_prompt, self.key)

    @property
    def form(self) -> Optional[Dict[str, Any]]:
        return FormSpec.combine(self.input_form, self.output_form)

    def with_form(self, form: Dict[str, Any]) -> "Item":
        return replace(self, input_form=None, output_form=None, form=form)

    @classmethod
    def from_record(cls, rec: Mapping[str, Any]) -> "Item":
        mx = rec.get("max_attempts")
        return cls(
            key=rec.get("key"), title=rec.get("title"), role=rec.get("role"), model=rec.get("model"),
            input_prompt=rec.get("input_prompt"), input_form=rec.get("input_form"), output_form=rec.get("output_form"),
            after=tuple(rec.get("after") or ()), max_attempts=DEFAULT_MAX_ATTEMPTS if mx is None else mx,
            final=bool(rec.get("final")), group=rec.get("group"), by=rec.get("by") or None,
            under=rec.get("under") or None, parent=rec.get("parent") or None, next=rec.get("next"),
            isolation=rec.get("isolation"), template=rec.get("template") or None, template_diff=rec.get("template_diff") or None,
            form=rec.get("form") or None, staged=bool(rec.get("staged")), flow_id=rec.get("flow_id") or None, goal=rec.get("goal") or "",
            constraints=tuple(rec.get("constraints") or ()), refs=tuple(dict(r) for r in rec.get("refs") or ()),
            why=dict(rec["why"]) if rec.get("why") else None,
        )

    def to_fields(self) -> Dict[str, Any]:
        out: Dict[str, Any] = {
            "key": self.key, "input_prompt": self.input_prompt, "role": self.role, "model": self.model,
            "after": list(self.after), "max_attempts": self.max_attempts, "final": self.final, "group": self.group,
        }
        if self.refs:
            out["refs"] = [dict(r) for r in self.refs]
        if self.why:
            out["why"] = dict(self.why)
        for name in ("by", "under", "parent", "next", "template", "template_diff", "input_form", "output_form"):
            val = getattr(self, name)
            if val not in (None, "", {}):
                out[name] = val
        if self.staged:
            out["staged"] = True
        if self.flow_id:
            out["flow_id"] = self.flow_id
        if self.isolation is not None:
            out["isolation"] = self.isolation
        return out

    to_state = to_fields


@dataclass(frozen=True)
class ItemLimits:
    items: int = 50
    directors: int = 10
    depth: int = 4
    yields: int = 5
    yield_children: int = 8


DEFAULT_LIMITS = ItemLimits()


@dataclass(frozen=True)
class RoleTraits:
    directs: Optional[str] = None
    writes: bool = False
    models: Optional[FrozenSet[str]] = None
    yields_to: Optional[Tuple[str, ...]] = None
    freeze_diff: bool = False


@dataclass(frozen=True)
class Blocked:
    key: str
    reason: str
    role: str


@dataclass(frozen=True)
class Why:
    kind: WhyKind
    blocked: Tuple[Blocked, ...] = ()
    basis_id: Optional[str] = None


def model_allowed(model: str, allowed: Iterable[str]) -> bool:
    """Whether ``model`` is allowed, admitting ``codex:<m>`` / ``copilot:<m>`` when its base is,
    and ``claude-<alias>-*`` when the alias is."""
    if model in allowed:
        return True
    if isinstance(model, str) and any(model.startswith(f"claude-{alias}-") for alias in ("haiku", "sonnet", "opus")
                                      if alias in allowed):
        return True  # a full Claude id of an allowed family: SRT needs it spelled out
    return isinstance(model, str) and any(
        b in allowed and model.startswith(b + ":") and len(model) > len(b) + 1 for b in (CODEX_MODEL, COPILOT_MODEL)
    )
