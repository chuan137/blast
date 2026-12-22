"""The form a pipeline skill declares: its inputs, and the check of the model's output against it
(docs/design/pipeline-skills.md section 3.1).

The scalar fields are ``core.forms.Field``; this module adds ``record``, ``from``, ``max_items``,
``one_of`` and ``on_invalid``. It accepts exact values only: tolerance for the ways a model words an
answer belongs to the pipeline that reads it.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..core.forms import Field, _check_scalar

LEAF_TYPES = ("text", "choice", "number", "ref", "boolean")
ON_INVALID = ("retry", "drop")
_LEAF_KEYS = ("name", "type", "options", "required", "default")
_EXTRA_KEYS = ("max_items", "on_invalid", "one_of")
_INVALID = object()  # a value that does not pass; None means "no value"


class FormError(ValueError):
    """A model output the form refuses as a whole: ask again."""


@dataclass(frozen=True)
class PipelineField:
    name: str
    leaf: Optional[Field] = None  # None: a record
    fields: Tuple["PipelineField", ...] = ()  # of a record
    multi: bool = False
    required: bool = False
    max_items: Optional[int] = None
    on_invalid: str = "retry"
    one_of: Optional[str] = None  # "<input field>.<key>"
    source: Optional[str] = None  # ``from``, input fields only


def _parse_field(d: Any, *, is_input: bool, nested: bool) -> PipelineField:
    if not isinstance(d, Mapping) or not isinstance(d.get("name"), str) or "type" not in d:
        raise ValueError(f"a form field needs a name and a type, got {d!r}")
    name, typ = d["name"], d["type"]
    multi = isinstance(typ, list)
    if multi:
        if len(typ) != 1:
            raise ValueError(f"field {name!r}: a list type names one type, e.g. [text]")
        typ = typ[0]
    record = typ == "record"
    if not record and typ not in LEAF_TYPES:
        raise ValueError(f"field {name!r}: type must be record or one of {', '.join(LEAF_TYPES)}, got {typ!r}")
    known = _EXTRA_KEYS + (("name", "type", "required", "fields") if record else _LEAF_KEYS)
    if is_input:
        known += ("from",)
    unknown = sorted(str(k) for k in set(d) - set(known))
    if unknown:
        raise ValueError(f"field {name!r}: unsupported attributes: {', '.join(unknown)}")
    on_invalid = d.get("on_invalid", "retry")
    if on_invalid not in ON_INVALID:
        raise ValueError(f"field {name!r}: on_invalid must be retry or drop, got {on_invalid!r}")
    max_items = d.get("max_items")
    if max_items is not None and (not multi or type(max_items) is not int or max_items < 1):
        raise ValueError(f"field {name!r}: max_items is a positive integer on a list")
    one_of = d.get("one_of")
    if one_of is not None and (record or not isinstance(one_of, str) or len(one_of.split(".")) != 2):
        raise ValueError(f"field {name!r}: one_of names <input field>.<key>, got {one_of!r}")
    leaf, subs = None, ()
    if record:
        if nested:
            raise ValueError(f"field {name!r}: a record nests only one level")
        if "fields" in d:
            if not isinstance(d["fields"], list) or not d["fields"]:
                raise ValueError(f"field {name!r}: fields must be a non-empty list")
            subs = _parse_fields(d["fields"], is_input=False, nested=True)
        elif not is_input:
            raise ValueError(f"field {name!r}: an output record declares its fields")
    else:
        leaf = Field.from_dict({k: d[k] for k in _LEAF_KEYS if k in d}, schema_version=2)
    return PipelineField(name, leaf, subs, multi, bool(d.get("required")), max_items, on_invalid, one_of,
                         d.get("from"))


def _parse_fields(decls: Sequence[Any], *, is_input: bool, nested: bool = False) -> Tuple[PipelineField, ...]:
    out = tuple(_parse_field(d, is_input=is_input, nested=nested) for d in decls)
    if len({f.name for f in out}) != len(out):
        raise ValueError("form field names must be unique")
    return out


def _blank(v: Any) -> bool:
    return v is None or (isinstance(v, str) and not v.strip())


def _allowed(path: str, inputs: Mapping[str, Any]) -> set:
    name, key = path.split(".")
    value = inputs.get(name) or []
    return {r.get(key) for r in (value if isinstance(value, list) else [value])}


def _problem(f: PipelineField, v: Any, inputs: Mapping[str, Any]) -> Optional[str]:
    """Why the scalar ``v`` does not pass, or None."""
    errors: List[str] = []
    _check_scalar(f.leaf, v, errors)
    if not errors and f.one_of and v not in _allowed(f.one_of, inputs):
        errors.append(f"{f.name}: {v!r} is not in {f.one_of}")
    return errors[0] if errors else None


def _record(fields: Sequence[PipelineField], data: Any, inputs: Mapping[str, Any],
            warnings: List[str]) -> Tuple[Optional[Dict[str, Any]], str]:
    """(the checked record, "") or (None, why the record is not acceptable)."""
    if not isinstance(data, Mapping):
        return None, f"not an object: {data!r}"[:200]
    unknown = sorted(str(k) for k in set(data) - {f.name for f in fields})
    if unknown:
        return None, f"unknown fields: {', '.join(unknown)}"
    out: Dict[str, Any] = {}
    for f in fields:
        value = _value(f, data.get(f.name), inputs, warnings)
        if value is _INVALID:
            return None, f"{f.name}: missing or invalid"
        if value is not None:
            out[f.name] = value
    return out, ""


def _value(f: PipelineField, v: Any, inputs: Mapping[str, Any], warnings: List[str]) -> Any:
    """The checked value of one field (None: omitted), or ``_INVALID`` when a required one fails.
    Raises FormError for a bad value whose ``on_invalid`` is retry."""
    default = f.leaf.default if f.leaf is not None else None
    missing = _INVALID if f.required else default
    if _blank(v):
        return missing

    def bad(why: str) -> Any:
        # A bad required value is judged by whatever holds it (the record, or the whole answer).
        if f.on_invalid == "retry":
            if f.required:
                return _INVALID
            raise FormError(why)
        warnings.append(f"dropped {why}")
        return missing

    if f.multi:
        if not isinstance(v, list):
            return bad(f"{f.name}: expected a list")
        items = []
        for item in v:
            if f.leaf is None:
                record, why = _record(f.fields, item, inputs, warnings) if f.fields else (item, "")
            else:
                why = _problem(f, item, inputs)
                record = None if why else item
            if not why:
                items.append(record)
            elif f.on_invalid == "drop":
                warnings.append(f"dropped {f.name} item: {why}")
            else:
                raise FormError(f"{f.name}: {why}")
        if f.max_items is not None and len(items) > f.max_items:
            if f.on_invalid == "retry":
                raise FormError(f"{f.name}: {len(items)} items, at most {f.max_items}")
            warnings.append(f"{f.name}: {len(items)} items, kept {f.max_items}")
            items = items[:f.max_items]
        return items if items or not f.required else _INVALID
    if f.leaf is None:
        record, why = _record(f.fields, v, inputs, warnings) if f.fields else (v, "")
        return bad(f"{f.name}: {why}") if why else record
    why = _problem(f, v, inputs)
    return bad(why) if why else v


@dataclass(frozen=True)
class PipelineForm:
    inputs: Tuple[PipelineField, ...]
    outputs: Tuple[PipelineField, ...]

    @classmethod
    def from_dict(cls, d: Any) -> "PipelineForm":
        if not isinstance(d, Mapping) or set(d) != {"schema_version", "fields"} or d["schema_version"] != 2:
            raise ValueError("a form is {schema_version: 2, fields: {input, output}}")
        fields = d["fields"]
        if not isinstance(fields, Mapping) or set(fields) - {"input", "output"} or not fields.get("output"):
            raise ValueError("form fields are {input: [...], output: [...]} with at least one output")
        inputs = _parse_fields(fields.get("input") or [], is_input=True)
        outputs = _parse_fields(fields["output"], is_input=False)
        names = {f.name for f in inputs}
        for f in outputs:
            for sub in (f, *f.fields):
                if sub.one_of and sub.one_of.split(".")[0] not in names:
                    raise ValueError(f"field {sub.name!r}: one_of names no input field: {sub.one_of}")
        return cls(inputs, outputs)

    def with_max_items(self, name: str, limit: int) -> "PipelineForm":
        return replace(self, outputs=tuple(replace(f, max_items=limit) if f.name == name else f
                                           for f in self.outputs))

    def check_output(self, data: Any, inputs: Mapping[str, Any]) -> Tuple[Dict[str, Any], List[str]]:
        """``(values, warnings)`` for a model's answer; FormError when it has to be asked again. A
        non-empty list whose items are all dropped is such a case, not an empty answer."""
        if not isinstance(data, Mapping):
            raise FormError("the answer is not an object")
        unknown = sorted(str(k) for k in set(data) - {f.name for f in self.outputs})
        if unknown:
            raise FormError(f"unknown fields: {', '.join(unknown)}")
        values: Dict[str, Any] = {}
        warnings: List[str] = []
        for f in self.outputs:
            given = data.get(f.name)
            value = _value(f, given, inputs, warnings)
            if value is _INVALID or (f.multi and given and not value):
                raise FormError(f"{f.name}: nothing valid" + (f" ({'; '.join(warnings)})" if warnings else ""))
            if value is not None:
                values[f.name] = value
        return values, warnings


__all__ = ["FormError", "PipelineField", "PipelineForm"]
