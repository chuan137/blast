"""Validation/check pure functions extracted from BlackboardMixin."""
import os
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .. import delegation, gittree
from ..common import SUMMARY_MAX_CHARS
from ..items import (
    BLOCKED_STATE, DONE as DONE_KEY, GATE_ENDED, Item, ItemRejected, RoleTraits,
    flow_bindings, flow_gates, folded, is_planned_item, is_comment_run, item_state, items_of,
    board as items_board, stored_state, directors_of, next_targets, report_schema,
)
from ..runs import pair_runs
from ..forms import Field, FormRejected, resolve_next_value, validate_form
from ..flow_run import gate_of, gate_drop


def _check_retest(t: Mapping[str, Any], key: str, answers: Sequence[str], retest: Optional[Sequence[str]],
                  roles: Mapping[str, RoleTraits]) -> List[Tuple[str, str, Optional[str]]]:
    """Return the test step, requesting writer and optional legacy delegation field."""
    names = [n for n in dict.fromkeys(retest or ()) if n]
    if not names:
        return []
    items = folded(t)
    if not answers:
        raise ItemRejected(f"item {key!r}: --retest goes with --answer (the answer to a guide request)")
    bindings = flow_bindings(t["entries"])
    out: List[Tuple[str, str, Optional[str]]] = []
    for g in answers:
        parent = items[g].get("parent")
        frozen = bindings.get(parent, {}).get("frozen_by", ())
        for name in names:
            if name in frozen:
                if stored_state(items[name]) != DONE_KEY or items[name].get("run"):
                    raise ItemRejected(f"item {key!r}: test step {name!r} is not settled")
                if not any(helper == name for helper, _, _ in out):
                    out.append((name, parent, None))
                continue
            helper = f"{delegation.container_of(items, parent) or parent}/{name}"
            value = (items[parent].get("form_values") or {}).get(name)
            h = items.get(helper)
            ok = (isinstance(value, Mapping) and value.get("phase") == "before" and h is not None
                  and getattr(roles.get(h.get("role") or ""), "freeze_diff", False)
                  and stored_state(h) in (DONE_KEY, BLOCKED_STATE))
            if not ok:
                raise ItemRejected(f"item {key!r}: nothing to retest as {name!r}: {parent!r} has no settled "
                                   f"upstream test step or frozen delegate for {name!r}")
            if (helper, parent, name) not in out:
                out.append((helper, parent, name))
    return out


def _check_delegates(t: Mapping[str, Any], key: str, pending: Sequence[str], values: Mapping[str, Any],
                     roles: Mapping[str, RoleTraits]) -> None:
    """ItemRejected when a pending role field cannot be delegated: its role is unknown or directs,
    or the delegate's key is already another item."""
    from ..items import HUMAN_ROLE
    items = folded(t)
    for name in pending:
        role = values[name]["role"]
        traits = roles.get(role)
        if traits is None or traits.directs or role == HUMAN_ROLE:
            raise ItemRejected(f"item {key!r}: field {name!r} cannot be delegated to role {role!r}")
        helper = delegation.delegate_key(items, key, name, values[name])
        have = items.get(helper)
        if have is not None and (have.get("role") != role or is_planned_item(items, have)):
            raise ItemRejected(f"item {key!r}: field {name!r} needs item {helper!r}, which is taken")


def _merge_checks(key: str, schema: Sequence[Field], current: Mapping[str, Any],
                  patch: Mapping[str, Any]) -> Dict[str, Any]:
    """``current`` with ``patch`` written over it; an empty value takes a field back. ItemRejected for
    an unknown, locked or wrongly typed field."""
    if not patch:
        raise ItemRejected(f"item {key!r}: nothing to check")
    by_name = {f.name: f for f in schema}
    errors = [f"{n}: expected a boolean" for n, v in patch.items()
              if n in by_name and by_name[n].type == "boolean" and not isinstance(v, bool)]
    try:
        validate_form(schema, patch, filler="output", complete=False, spill=True)
    except FormRejected as e:
        errors += [x for x in e.errors if x not in errors]
    if errors:
        raise ItemRejected(f"item {key!r}: form refused: {'; '.join(errors)}")
    merged = {**current, **patch}
    return {n: v for n, v in merged.items() if v not in (None, "", [])}


def _check_envelope(t: Dict[str, Any], item: Item, batch: List[Item], form: Optional[Mapping[str, Any]],
                    explicit_next: Any, summary: Dict[str, Any], templates: Optional[Mapping[str, Any]],
                    *, declined: bool = False, route: bool = True, file_exists=None,
                    form_defaults: Optional[Mapping[str, Any]] = None, summary_errors: Sequence[str] = ()
                    ) -> Tuple[Optional[Dict[str, Any]], Optional[List[str]], List[str]]:
    """The form and ``next`` of a report (see ``report_item``): ``(completed form or None, resolved
    next or None, staged siblings to activate)``. ``route`` off: only the form is checked, no
    ``next`` is read. ItemRejected when the form breaks its schema or ``next`` is not allowed;
    ``summary_errors`` are refused in the same list as the form's."""
    from ..items import DONE as DONE_KEY, items_of, stored_state, folded

    key = item.key
    schema = report_schema(item, templates, form_defaults)
    formd: Optional[Dict[str, Any]] = None
    if schema is not None:
        if declined:
            formd = {}
        else:
            values = dict(form or {})
            try:
                formd, _warnings = validate_form(schema, values, filler="output", file_exists=file_exists,
                                                 spill=True)
            except FormRejected as e:
                raise ItemRejected(f"item {key!r}: form refused: {FormRejected([*summary_errors, *e.errors])}")
    elif item.role is not None or form:
        raise ItemRejected(f"item {key!r} has no form to fill")
    if summary_errors:
        raise ItemRejected(f"item {key!r}: form refused: {FormRejected(summary_errors)}")
    if not route:
        return formd, None, [], []
    try:
        resolved = resolve_next_value(item.next, formd or dict(form or {}), explicit_next)
    except ValueError as e:
        raise ItemRejected(f"item {key!r}: {e}")
    nxt = list(resolved) if resolved else None
    board = items_of(t["entries"])
    states = {k: stored_state(v) for k, v in folded(t).items()}
    batch_keys = {it.key for it in batch}
    activates: List[str] = []
    may_done = DONE_KEY in next_targets(item.next)
    problems: List[str] = []
    live: List[str] = []
    for tgt in nxt or ():
        if tgt == DONE_KEY:
            if not may_done:
                problems.append(f"item {key!r}: next done is the creator's to prefill; "
                                   f"this item's next does not have it")
                continue
            live.append(tgt)
            continue
        if tgt == key:
            problems.append(f"item {key!r} cannot have itself as next")
            continue
        if tgt in batch_keys:
            live.append(tgt)
            continue
        other = board.get(tgt)
        if other is None:
            problems.append(f"item {key!r}: next {tgt!r} is no item of the task")
            continue
        if other.parent != item.parent:
            problems.append(f"item {key!r}: next {tgt!r} is not a sibling "
                               f"(parent {other.parent!r}, not {item.parent!r})")
            continue
        st = states.get(tgt)
        if st in ("done", "dropped"):
            problems.append(f"item {key!r}: next {tgt!r} is {st}")
            continue
        if st not in ("staged", "open", "running", "waiting", "blocked"):
            problems.append(f"item {key!r}: next {tgt!r} has an unexpected state {st!r}")
            continue
        live.append(tgt)
        if st == "staged":
            activates.append(tgt)
    if problems:
        if explicit_next is not None:  # the reporter routed this itself: its own mistake
            raise ItemRejected(problems[0])
        # the route is the creator's: a stale target never refuses the worker's result. The report
        # is written with the targets still valid; with none left its next is empty, the branch
        # stops and the director re-routes it (``route_error`` says why)
        return formd, live or None, activates if live else [], problems
    return formd, nxt, activates, []
