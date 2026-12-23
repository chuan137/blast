"""forms — form binding, validate_add, and per-item git totals."""
from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from ..common import summary_points, summary_title
from ..forms import (
    ROLE, Field, FormRejected, FormSpec, apply_form_defaults, check_reserved,
    default_template_for, get_template, locked_inputs,
)
from ..runs import item_gits
from .model import Item, ItemRejected, Entries


def _spec(item: Item) -> FormSpec:
    return FormSpec.parse(item.template, item.template_diff, item.form, role=item.role)

def item_schema(item: Item, templates: Optional[Mapping[str, Any]] = None) -> Optional[Tuple[Field, ...]]:
    try:
        return _spec(item).schema(templates)
    except ValueError as e:
        raise ItemRejected(f"item {item.key!r}: {e}")

def _safe_schema(item: Item, templates: Optional[Mapping[str, Any]] = None,
                 defaults: Optional[Mapping[str, Any]] = None) -> Sequence[Field]:
    try:
        schema = item_schema(item, templates) or ()
        return with_form_defaults(item.key, schema, defaults) if defaults is not None else schema
    except (ItemRejected, ValueError):
        return ()

def project_output(report: Optional[Mapping[str, Any]], git: Any, declined: bool) -> Dict[str, Any]:
    """Output envelope for the selected report or block, separate from its form values."""
    rec = report or {}
    return {"title": summary_title(rec.get("summary")) or None, "points": summary_points(rec.get("summary")),
            "refs": rec.get("refs") or [], "git": git, "declined": bool(declined or rec.get("declined")),
            "items": rec.get("items") or [], "close": rec.get("close")}

def project_forms(schema: Sequence[Field], values: Optional[Mapping[str, Any]]) -> Dict[str, Any]:
    """Project creator configuration and executor results without echoing inputs from old reports."""
    from ..delegation import field_role
    inputs: Dict[str, Any] = {"fields": [], "values": {}}
    outputs: Dict[str, Any] = {"fields": [], "values": dict(values or {})}
    for f in schema:
        definition = {**f.to_dict(), "fill": f.fill}
        if f.fill == "input":
            inputs["fields"].append({**definition, "locked": True})
            if f.type == ROLE:
                inputs["values"][f.name] = outputs["values"].get(f.name, field_role(f))
            elif f.value is not None:
                inputs["values"][f.name] = f.value
            outputs["values"].pop(f.name, None)
        else:
            outputs["fields"].append(definition)
            if f.type == ROLE:
                inputs["values"][f.name] = field_role(f)
            elif f.value is not None:
                outputs["values"].setdefault(f.name, f.value)
    return {"input_form": inputs, "output_form": outputs}

def approval_values(item: Item, templates: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    return next(({f.name: "yes"} for f in _safe_schema(item, templates) if f.type == "choice" and "yes" in f.options), None)

def with_form_defaults(key: str, schema: Sequence[Field], defaults: Optional[Mapping[str, Any]]) -> Tuple[Field, ...]:
    try:
        return apply_form_defaults(schema, defaults)
    except (FormRejected, ValueError) as e:
        raise ItemRejected(f"item {key!r}: invalid form default: {e}")

def report_schema(item: Item, templates: Optional[Mapping[str, Any]] = None,
                  form_defaults: Optional[Mapping[str, Any]] = None) -> Optional[Tuple[Field, ...]]:
    schema = item_schema(item, templates)
    if schema is None and item.role is not None:
        base = default_template_for(item.role, templates)
        schema = base.fields if base is not None else None
    return with_form_defaults(item.key, schema, form_defaults) if schema is not None else None

def bind_form(item: Item, templates: Optional[Mapping[str, Any]] = None,
              form_defaults: Optional[Mapping[str, Any]] = None) -> Item:
    """Validate and bind ``item``'s form/template according to its role."""
    from dataclasses import replace
    try:
        spec = _spec(item)
        check_reserved(spec.reserved_names())
        if spec.conflicts:
            raise ValueError("form.fields is a whole schema; it takes no template or template_diff")
        if item.role is None:
            if item.template or item.form:
                spec.schema(templates)
            return item
        if spec.is_custom:
            bound = item
        elif item.template:
            bound = replace(item, template=get_template(item.template, templates).id)
        else:
            base = default_template_for(item.role, templates)
            if base is None:
                raise ValueError(f"role {item.role!r} has no default form template; pass template or form")
            bound = replace(item, template=base.id)
        schema = _spec(bound).schema(templates)
    except ValueError as e:
        raise ItemRejected(f"item {item.key!r}: {e}")
    if not form_defaults or not schema:
        return bound
    taken = {f.name: f.value for old, f in zip(schema, with_form_defaults(bound.key, schema, form_defaults))
             if f.value != old.value}
    return bound.with_form(_spec(bound).with_values(taken)) if taken else bound


def step_gits(entries: Iterable[Mapping[str, Any]]) -> Dict[str, Dict[str, Any]]:
    out: Dict[str, Dict[str, Any]] = {}
    for key, g in item_gits(list(entries)).items():
        files = [f.get("path") if isinstance(f, dict) else f for f in g.get("files") or ()]
        out[key] = {
            "files": [f for f in files if isinstance(f, str)],
            "added": int(g.get("added") or 0), "deleted": int(g.get("deleted") or 0),
            **({"diff_ref": g["diff_ref"]} if g.get("diff_ref") else {}),
        }
    return out
