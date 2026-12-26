"""Work-item forms: field model, built-in templates, validation and ``next`` resolution
(docs/design/work-item-forms.md section 4).

An input provider (planner or parent agent) fills the locked input
fields (``files``, ``topic``) when it adds the item, optionally edits the template's fields
(recorded by ``diff_template``), and the executor fills the output fields. This module
is pure data: it does not read the board and the scheduler does not look inside a form.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, fields as dc_fields, replace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple, Union

from .ref_header import HEADER_CHARS, SUMMARY_CHARS as PREVIEW_CHARS, ref_header
from .common import SUMMARY_MAX_CHARS, SUMMARY_POINT_MAX_CHARS, SUMMARY_TITLE_MAX_CHARS

FIELD_TYPES = ("text", "choice", "number", "ref", "boolean", "role")
# ``role``: a field another role resolves; the harness delegates it (docs/design/form-role-fields.md)
ROLE = "role"
ROLE_WHEN = (None, "has_diff")
ROLE_PHASES = ("after", "before")  # role fields: delegate after the item reports (default) or before its first run
ROLE_ON_HALT = ("resume", "stop")  # role fields: a halting verdict resumes the item (default) or stops its branch
# A ``text`` field takes a string of any length or a stored file ``{"type": "file", "value": path,
# "preview": ..., "chars": n}``; a string over LONG_TEXT_CHARS is saved under refs/ when it is reported.
LONG_TEXT_CHARS = 300
# The one definition of a step-artifact citation line, ``<field>: refs/<task>/<key>.<artifact>.json``
# (``blast bb test run`` writes ``...tests.json``); any field may carry one. Used by the preview
# below and by the prompt's citation line.
ARTIFACT_REF_RE = re.compile(r"\b([a-z][a-z0-9_]*): (refs/\S+\.[a-z][a-z0-9_]*\.json)")
FILL_FROM_RE = re.compile(r"^[a-z][a-z0-9_]*\.json$")  # a ``fill_from`` artifact: ``<artifact>.json``
# UNION_BASES / CONSTRAINTS below are the union-type variants and their checks; not the task-level
# common.CONSTRAINTS_MAX_CHARS, which bounds an item's ``constraints`` list.
# A field's ``type`` may instead be a union: a list of variants ``{base: {constraint: arg}}``, e.g.
# ``[{"text": {"len_lt": 200}}, {"file": {"exists_in": "refs"}}]``. A value matches the variant of its
# shape (text: a string; file: ``{"type": "file", "value": path}``) whose constraints all hold.
UNION_BASES = ("text", "file")
FileExists = Callable[[str], bool]


@dataclass(frozen=True)
class Constraint:
    """A check the harness runs on one union variant: ``bases`` it applies to, ``arg_ok`` the argument a
    form definition may give it (``arg_doc`` says which), ``check(arg, value, file_exists)`` the problem
    with ``value`` (None when it holds)."""
    bases: Tuple[str, ...]
    arg_ok: Callable[[Any], bool]
    arg_doc: str
    check: Callable[[Any, Any, Optional[FileExists]], Optional[str]]


def _len_lt(n: int, v: str, _fe: Optional[FileExists]) -> Optional[str]:
    return None if len(v) < n else f"{len(v)} chars, must be under {n}"


def _exists_in(root: str, v: Mapping[str, Any], fe: Optional[FileExists]) -> Optional[str]:
    path = v["value"]
    if not path.startswith(root + "/"):
        return f"{path!r} is not under {root}/"
    if fe is None:
        return f"{path!r}: no file store to check it in"
    return None if fe(path) else f"{path!r} does not exist"


# The constraints the harness knows; a form definition naming any other is invalid.
CONSTRAINTS: Dict[str, Constraint] = {
    "len_lt": Constraint(("text",), lambda a: isinstance(a, int) and not isinstance(a, bool) and a > 0,
                         "a positive integer", _len_lt),
    "exists_in": Constraint(("file",), lambda a: a in ("refs",), "refs", _exists_in),
}
REF_KINDS = ("file", "record", "url", "pr", "commit")
FILLERS = ("input", "output")
_LEGACY_FILLERS = {"creator": "input", "person": "input", "agent": "output"}
DISPLAYS = ("body", "compact", "chip")
TONES = ("pass", "fail", "warn", "")  # "": neutral
RESERVED_FIELDS = ("input_prompt", "summary", "refs")
PROSE_WALL_CHARS = 350
STUB_POINTER_CHARS = 160
_STUB_POINTER_RE = re.compile(r"\bsee\s+(the\s+)?(attach\w*|ref\w*|above|below|report|summary)\b", re.I)
DONE = "done"

_URL_RE = re.compile(r"^https?://\S+$")
_PR_RE = re.compile(r"^(?:#?\d+|https?://\S+)$")
_STRUCTURED_TEXT_RE = re.compile(r"(?:^|\n)\s*(?:[-*+]|\d+[.)]|#{1,6}|[|])\s")


def check_reserved(fields: Sequence[Any]) -> None:
    """Refuse record fields in a form: ``input_prompt`` lives on the ITEM, ``summary``
    on the REPORT, ``refs`` on either."""
    for f in fields or ():
        name = f.get("name") if isinstance(f, Mapping) else getattr(f, "name", f)
        if name in RESERVED_FIELDS:
            raise ValueError(_reserved_msg(name))


def _reserved_msg(name: str) -> str:
    use = {"input_prompt": "the item input_prompt",
           "summary": "--summary / --point", "refs": "--ref"}[name]
    return f"{name}: reserved record field, not a form field; use {use}"


class FormRejected(ValueError):
    """A form that breaks its schema; the message lists every problem."""

    def __init__(self, errors: Sequence[str]):
        self.errors = list(errors)
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True)
class Field:
    """One field of a form. Every ``required`` field for a filler rejects the write when missing.
    ``value`` is what the creator prefilled. A complete report also checks a filled value against
    another field's (``matches``) and against a fixed one (``equals``).

    ``inline`` keeps the value in the record (never a stored file); a field with ``matches`` or ``equals``
    is inline anyway, so only the *target* of a ``matches`` needs it. ``display``, ``summary_of`` and
    ``tones`` only tell a view how to show the value."""
    name: str
    type: Union[str, Tuple[Dict[str, Dict[str, Any]], ...]] = "text"  # a FIELD_TYPES name or a union
    label: str = ""
    multi: bool = False
    kind: Optional[str] = None  # ref fields: one of REF_KINDS
    options: Tuple[str, ...] = ()  # choice fields
    halt_on: Tuple[str, ...] = ()  # choice fields: values that halt downstream route & wake director
    recommended: Optional[str] = None
    background: str = ""  # choice / boolean fields: why it is asked, or a todo's notes and command; Markdown
    option_notes: Optional[Dict[str, str]] = None  # choice fields: option -> its consequence, one line
    allow_other: bool = False  # choice fields: a person may answer with free text instead of an option
    required: bool = False
    fill: str = "output"
    locked: Optional[bool] = None  # None: locked for input fields
    core: bool = False
    value: Any = None
    matches: Optional[str] = None  # the field of the same form whose non-empty value this one repeats
    equals: Any = None  # the only value a report accepts
    role: Optional[str] = None  # role fields: the role that resolves it
    when: Optional[str] = None  # role fields: None (always) or "has_diff"
    max_rounds: int = 5  # role fields: halting verdicts before the item blocks
    phase: str = "after"  # role fields: "before" delegates when the item opens, before its first run
    on_halt: Union[str, Mapping[str, str]] = "resume"
    inline: bool = False  # text fields: never stored as a file
    display: Optional[str] = None  # one of DISPLAYS
    summary_of: Optional[str] = None  # the field this one's value, when filled, is shown in place of
    tones: Optional[Dict[str, str]] = None  # choice fields: option -> one of TONES
    fill_from: Optional[str] = None  # text fields: the step artifact (``<name>.json``, e.g. tests.json) a report fills it from

    default: Any = None  # schema default, independent of the bound form value
    description: str = ""  # instructions for agents using this field

    def __post_init__(self) -> None:
        if self.fill == "person":
            object.__setattr__(self, "fill", "input")
            if self.locked is None:
                object.__setattr__(self, "locked", False)
        elif isinstance(self.fill, str) and self.fill in _LEGACY_FILLERS:
            object.__setattr__(self, "fill", _LEGACY_FILLERS[self.fill])
        if not isinstance(self.description, str):
            raise ValueError(f"{self.name}: description must be text")
        if not re.match(r"^[a-z][a-z0-9_]*$", self.name or ""):
            raise ValueError(f"invalid field name {self.name!r}")
        if self.matches is not None:
            if not isinstance(self.matches, str) or not re.match(r"^[a-z][a-z0-9_]*$", self.matches):
                raise ValueError(f"field {self.name!r}: matches must be a field name, got {self.matches!r}")
            if self.matches == self.name:
                raise ValueError(f"field {self.name!r}: matches cannot point at itself")
        if self.summary_of is not None:
            if not isinstance(self.summary_of, str) or not re.match(r"^[a-z][a-z0-9_]*$", self.summary_of):
                raise ValueError(f"field {self.name!r}: summary_of must be a field name, got {self.summary_of!r}")
            if self.summary_of == self.name:
                raise ValueError(f"field {self.name!r}: summary_of cannot point at itself")
        if self.fill_from is not None:
            if not isinstance(self.fill_from, str) or not FILL_FROM_RE.match(self.fill_from):
                raise ValueError(f"field {self.name!r}: fill_from must be an artifact file name like "
                                 f"tests.json, got {self.fill_from!r}")
            if self.type != "text":
                raise ValueError(f"field {self.name!r}: fill_from is for text fields")
        if not isinstance(self.inline, bool):
            raise ValueError(f"field {self.name!r}: inline must be a boolean, got {self.inline!r}")
        if self.display is not None and self.display not in DISPLAYS:
            raise ValueError(f"field {self.name!r}: display must be one of {', '.join(DISPLAYS)}, got {self.display!r}")
        if isinstance(self.type, (list, tuple)):
            object.__setattr__(self, "type", _union_type(self.name, self.type))
        elif self.type not in FIELD_TYPES:
            raise ValueError(f"field {self.name!r}: type must be one of {', '.join(FIELD_TYPES)}, got {self.type!r}")
        if self.fill not in FILLERS:
            raise ValueError(f"field {self.name!r}: fill must be one of {', '.join(FILLERS)}, got {self.fill!r}")
        if self.type == ROLE:
            if not self.options and (not isinstance(self.role, str) or not self.role or self.role == "none"):
                raise ValueError(f"role field {self.name!r} needs a role")
            if self.when not in ROLE_WHEN:
                raise ValueError(f"field {self.name!r}: when must be has_diff, got {self.when!r}")
            if isinstance(self.max_rounds, bool) or not isinstance(self.max_rounds, int) or self.max_rounds < 1:
                raise ValueError(f"field {self.name!r}: max_rounds must be a positive integer")
            if self.phase not in ROLE_PHASES:
                raise ValueError(f"field {self.name!r}: phase must be one of {', '.join(ROLE_PHASES)}, got {self.phase!r}")
            if isinstance(self.on_halt, Mapping):
                if "default" not in self.on_halt or any(
                        not isinstance(k, str) or not k.strip() or v not in ROLE_ON_HALT
                        for k, v in self.on_halt.items()):
                    raise ValueError(f"field {self.name!r}: on_halt must map verdicts and default to resume or stop")
            elif self.on_halt not in ROLE_ON_HALT:
                raise ValueError(f"field {self.name!r}: on_halt must be one of {', '.join(ROLE_ON_HALT)}, got {self.on_halt!r}")
            if self.phase == "before" and self.when is not None:
                raise ValueError(f"field {self.name!r}: a before field has no diff to wait for, so no when")
            if self.required or self.multi or (self.fill == "input" and self.phase != "before"):
                raise ValueError(f"role field {self.name!r} takes no required or multi and must run before implementation when used as input")
        elif (self.role is not None or self.when is not None or self.max_rounds != 5
              or self.phase != "after" or self.on_halt != "resume"):
            raise ValueError(f"field {self.name!r}: only role fields have role/when/max_rounds/phase/on_halt")
        if self.type == "choice":
            if not self.options:
                raise ValueError(f"choice field {self.name!r} needs options")
            if self.recommended is not None and self.recommended not in self.options:
                raise ValueError(f"field {self.name!r}: recommended {self.recommended!r} is not an option")
            if any(h not in self.options for h in self.halt_on):
                bad = [h for h in self.halt_on if h not in self.options]
                raise ValueError(f"field {self.name!r}: halt_on {bad!r} must be in options")
            notes = self.option_notes or {}
            if not isinstance(notes, Mapping) or any(k not in self.options or not isinstance(v, str) for k, v in notes.items()):
                raise ValueError(f"field {self.name!r}: option_notes must map options to text")
            tones = self.tones or {}
            if not isinstance(tones, Mapping) or any(k not in self.options or v not in TONES for k, v in tones.items()):
                raise ValueError(f"field {self.name!r}: tones must map options to pass, fail, warn or ''")
        elif (self.options and self.type != ROLE) or self.halt_on:
            raise ValueError(f"field {self.name!r}: only choice fields have options/halt_on")
        if self.type != "choice" and ((self.background and self.type != "boolean")
                                      or (self.option_notes and self.type != ROLE)
                                      or self.allow_other or self.tones is not None):
            raise ValueError(f"field {self.name!r}: option_notes, allow_other and tones are for choice fields "
                             f"(background also for boolean fields)")
        if self.type == "boolean" and self.equals is not None and not isinstance(self.equals, bool):
            raise ValueError(f"field {self.name!r}: equals of a boolean field is true or false, got {self.equals!r}")
        if self.type == "ref":
            if self.kind is not None and self.kind not in REF_KINDS:
                raise ValueError(f"field {self.name!r}: kind must be one of {', '.join(REF_KINDS)}, got {self.kind!r}")
        elif self.kind is not None:
            raise ValueError(f"field {self.name!r}: only ref fields have a kind")

        if self.default is not None:
            errors: List[str] = []
            if self.multi and not isinstance(self.default, list):
                errors.append("expected a list")
            elif self.type in (ROLE, "choice") and not self.multi:
                if self.default not in self.options:
                    errors.append("expected one of the declared options")
            else:
                for value in (self.default if self.multi else [self.default]):
                    _check_scalar(self, value, errors)
            if errors:
                raise ValueError(f"{self.name}: invalid default: {', '.join(errors)}")
            if self.value is None:
                object.__setattr__(self, "value", self.default)

    def stops_on(self, halted: Sequence[str]) -> bool:
        """Only values that actually halted the delegate participate. A stop wins a tie."""
        policy = self.on_halt
        if isinstance(policy, str):
            return policy == "stop"
        return any(policy.get(value, policy["default"]) == "stop" for value in halted)

    @property
    def is_union(self) -> bool:
        return isinstance(self.type, tuple)

    @property
    def is_locked(self) -> bool:
        return self.fill == "input" if self.locked is None else self.locked

    @classmethod
    def from_dict(cls, d: Mapping[str, Any], *, schema_version: int = 1) -> "Field":
        if type(schema_version) is not int or schema_version not in (1, 2):
            raise ValueError(f"unknown form schema version {schema_version!r}")
        if schema_version == 2:
            if "options" in d and not isinstance(d["options"], (list, tuple)):
                raise ValueError("options must be a list")
            if "multi" in d or "value" in d:
                raise ValueError("use type: [T] for a list and default for a schema default")
            if "type" not in d:
                d = _infer_role(d)
            if d.get("type") == ROLE and d.get("fill") == "input":
                d = {"phase": "before", **d}
            if d.get("type") == ROLE and ("role" in d or not d.get("options")):
                raise ValueError("a role field declares its allowed roles in options")
        known = {f.name for f in dc_fields(cls)}
        unknown = sorted(set(d) - known)
        if unknown:
            raise ValueError(f"unknown field attributes: {', '.join(unknown)}")
        kw = dict(d)
        typ = kw.get("type")
        if schema_version == 2 and isinstance(typ, list) and len(typ) == 1 and isinstance(typ[0], str):
            kw.update(type=typ[0], multi=True)
        options = []
        notes = dict(kw.get("option_notes") or {})
        for option in kw.get("options") or ():
            if isinstance(option, Mapping):
                if set(option) != {"value", "description"} or not isinstance(option["description"], str):
                    raise ValueError("an option needs a value and a description")
                key = option["value"]
                if not isinstance(key, str) or (key in notes and notes[key] != option["description"]):
                    raise ValueError(f"invalid or conflicting option {key!r}")
                notes[key] = option["description"]
            else:
                key = option
            if not isinstance(key, str) or not key or key in options:
                raise ValueError(f"invalid or duplicate option {key!r}")
            options.append(key)
        kw["options"] = tuple(options)
        if notes:
            kw["option_notes"] = notes
        kw["halt_on"] = tuple(kw.get("halt_on") or ())
        return cls(**kw)

    def instructions(self, prefilled: Optional[Mapping[str, Any]] = None,
                     defaults: Optional[Mapping[str, Any]] = None) -> str:
        """Render the schema contract for planners and workers."""
        def literal(value: Any) -> str:
            return json.dumps(value, ensure_ascii=False)

        notes = self.option_notes or {}
        default = self.default
        if default is None and self.fill == "input" and defaults:
            default = defaults.get(self.name)
        if self.type == ROLE and not self.options:
            default = self.value.get("role") if isinstance(self.value, Mapping) else self.role
        if default is None and self.type == ROLE:
            default_text = "关闭"
        elif default is None:
            default_text = "无默认值，必须填写" if self.required else "无默认值，可省略"
        else:
            default_text = literal(default)
            if isinstance(default, str) and default in notes:
                default_text += f"（{notes[default]}）"
        choices = [f"{literal(v)} — {notes[v]}" if v in notes else literal(v) for v in self.options]
        if self.type == ROLE:
            if not choices:
                choices.append(literal({"role": self.role}))
            choices.insert(0, "null — 关闭")
            if self.when == "has_diff" and default is not None:
                default_text += "（有改动时委派）"
        if self.allow_other:
            choices.append("自定义字符串")
        types = {"text": "字符串", "number": "数字", "boolean": "true 或 false", "ref": self.kind or "工作项或资源引用"}
        accepted = "、".join(choices) or (type_label(self.type) if self.is_union else types[self.type])
        if self.multi:
            accepted = f"列表，元素为 {accepted}"
        current = ""
        if prefilled is not None and self.name in prefilled:
            current = f"\n本项取值：{literal(prefilled[self.name])}"
        return (f"含义：{self.description or self.label or '未提供字段说明'}\n"
                f"默认值：{default_text}\n可选值：{accepted}{current}")

    def to_dict(self) -> Dict[str, Any]:
        """Only what differs from the defaults (plus name and type), so records stay small."""
        out: Dict[str, Any] = {"name": self.name, "type": self.type}
        if self.is_union:
            out["type"] = [{b: dict(c) for b, c in v.items()} for v in self.type]
        for f in dc_fields(self):
            v = getattr(self, f.name)
            if f.name in out or v == f.default:
                continue
            out[f.name] = list(v) if isinstance(v, tuple) else v
        return out


def _infer_role(field: Mapping[str, Any]) -> Mapping[str, Any]:
    """Decode role:NAME in untyped v2 declarations. Keep stored schemas and explicit types literal."""
    default = field.get("default")
    options = field.get("options") or []
    values = [o.get("value") if isinstance(o, Mapping) else o for o in options]
    names = values + ([default] if default is not None else [])
    if not any(isinstance(v, str) and v.startswith("role:") for v in names):
        return field
    if not all(isinstance(v, str) and re.fullmatch(r"role:[a-z][a-z0-9_-]{0,63}", v) for v in names):
        raise ValueError(f"{field.get('name')}: use role:NAME consistently for delegation options and defaults")
    roles = [{**o, "value": v[5:]} if isinstance(o, Mapping) else v[5:] for o, v in zip(options, values)]
    return {**field, "type": ROLE, "options": roles or [default[5:]],
            "default": default[5:] if default else None}


def grouped_fields(fields: Sequence[Field]) -> Dict[str, List[Dict[str, Any]]]:
    """Serialize fields under their input/output group, without a redundant per-field ``fill``."""
    groups: Dict[str, List[Dict[str, Any]]] = {"input": [], "output": []}
    for field in fields:
        definition = field.to_dict()
        definition.pop("fill", None)
        groups[field.fill].append(definition)
    return {name: entries for name, entries in groups.items() if entries}


def _union_type(name: str, variants: Sequence[Any]) -> Tuple[Dict[str, Dict[str, Any]], ...]:
    """A union ``type`` checked and normalised to ``({base: {constraint: arg}}, ...)``; a bare base name
    is a variant without constraints. ValueError for an unknown base or a constraint the harness lacks."""
    if not variants:
        raise ValueError(f"field {name!r}: a union type needs at least one variant")
    out: List[Dict[str, Dict[str, Any]]] = []
    for v in variants:
        if isinstance(v, str):
            v = {v: {}}
        if not isinstance(v, Mapping) or len(v) != 1:
            raise ValueError(f"field {name!r}: a union variant is {{base: {{constraint: arg}}}}, got {v!r}")
        (base, cons), = v.items()
        if base not in UNION_BASES:
            raise ValueError(f"field {name!r}: union base must be one of {', '.join(UNION_BASES)}, got {base!r}")
        if any(base in o for o in out):
            raise ValueError(f"field {name!r}: union base {base!r} appears twice")
        if not isinstance(cons, Mapping):
            raise ValueError(f"field {name!r}: {base} constraints must be an object, got {cons!r}")
        for c, arg in cons.items():
            known = CONSTRAINTS.get(c)
            if known is None:
                raise ValueError(f"field {name!r}: unknown constraint {c!r} (the harness has "
                                 f"{', '.join(CONSTRAINTS)})")
            if base not in known.bases:
                raise ValueError(f"field {name!r}: constraint {c!r} applies to {', '.join(known.bases)}, not {base}")
            if not known.arg_ok(arg):
                raise ValueError(f"field {name!r}: {c} takes {known.arg_doc}, got {arg!r}")
        out.append({base: dict(cons)})
    return tuple(out)


def type_label(t: Any) -> str:
    """A field type as one line: ``text`` or ``text(len_lt=200) | file(exists_in=refs)``."""
    if not isinstance(t, (list, tuple)):
        return str(t)
    parts = []
    for v in t:
        (base, cons), = v.items()
        args = ", ".join(f"{c}={a}" for c, a in cons.items())
        parts.append(f"{base}({args})" if args else base)
    return " | ".join(parts)


def preview_of(text: str) -> str:
    """The ref header or first paragraph of ``text``, at most PREVIEW_CHARS; a ``<field>: refs/....<artifact>.json`` citation
    that this cuts off is kept on a line of its own, so it can still be read from the value."""
    head = ref_header(text, strict=True) or re.split(r"\n\s*\n", text.strip(), maxsplit=1)[0]
    head = head if len(head) <= PREVIEW_CHARS else head[:PREVIEW_CHARS - 1] + "…"
    m = ARTIFACT_REF_RE.search(text)
    return head if not m or m.group(0) in head else f"{head}\n{m.group(0)}"


def file_value(path: str, text: Optional[str] = None) -> Dict[str, Any]:
    """A stored file as a field value; ``text``, the file's content, adds its ``preview`` and ``chars``."""
    out: Dict[str, Any] = {"type": "file", "value": path}
    if text is not None:
        out.update(preview=preview_of(text), chars=len(text))
    return out


_DOC_TAG_RE = re.compile(r"^</?[^\s<>/]+>$")


def parse_form_doc(text: str, names: Sequence[str]) -> Dict[str, str]:
    """A form document as ``{name: text}``: one ``<name>`` ... ``</name>`` section per field, each tag
    alone on its line. Only the tags of ``names`` count; between them the lines are taken as they are
    (nothing is escaped or decoded), without the blank lines around them; an empty section is left out.
    This is not XML. ValueError on text outside a section (a misspelled opening tag included), a missing
    closing tag, a field written twice, or a document with no section."""
    known = ", ".join(f"<{n}>" for n in names)
    found: Dict[str, str] = {}
    current: Optional[str] = None
    opened = 0
    body: List[str] = []
    for no, line in enumerate(text.split("\n"), 1):
        tag = line.rstrip()
        if current is not None:
            if tag != f"</{current}>":
                body.append(line)
                continue
            while body and not body[0].strip():
                body.pop(0)
            while body and not body[-1].strip():
                body.pop()
            found[current] = "\n".join(body)
            current, body = None, []
        elif tag:
            name = tag[1:-1] if tag.startswith("<") and tag.endswith(">") else None
            if name not in names:
                what = f"unknown tag {tag}" if _DOC_TAG_RE.match(tag) else "text outside a field section"
                raise ValueError(f"line {no}: {what}; the fields of this form are {known}")
            if name in found:
                raise ValueError(f"line {no}: <{name}> is written twice")
            current, opened = name, no
    if current is not None:
        raise ValueError(f"<{current}> (line {opened}) has no closing </{current}> on a line of its own")
    if not found:
        raise ValueError(f"the document has no field section; write {known}, each tag on its own line")
    return {k: v for k, v in found.items() if v}


def accepts_file(f: Field) -> bool:
    if f.is_union:
        return any("file" in v for v in f.type)
    return f.type == "text" and not f.inline and f.matches is None and f.equals is None


def _shape_of(v: Any) -> Optional[str]:
    if isinstance(v, str):
        return "text"
    if (isinstance(v, Mapping) and {"type", "value"} <= set(v) <= {"type", "value", "preview", "chars"}
            and v.get("type") == "file" and isinstance(v.get("value"), str) and v["value"].strip()
            and isinstance(v.get("preview", ""), str) and isinstance(v.get("chars", 0), int)):
        return "file"
    return None


def _body_len(v: str) -> int:
    """Length of ``v`` without a leading ref header (title/description front matter): the header is
    the file's label, not its content, so it does not count toward LONG_TEXT_CHARS."""
    if ref_header(v) is None:
        return len(v)
    text = v.replace("\r\n", "\n")
    end = re.search(r"(?m)^---[ \t]*$", text[4:HEADER_CHARS])
    return len(text[4 + end.end():].strip()) if end else len(v)


def text_too_long(f: Field, v: str) -> bool:
    """Whether ``v`` must go to a file: the field accepts one and ``v`` is over LONG_TEXT_CHARS or a
    union's text variant refuses it."""
    if not accepts_file(f):
        return False
    if _body_len(v) > LONG_TEXT_CHARS:
        return True
    errors: List[str] = []
    if f.is_union:
        _check_union(f, v, errors, None)
    return bool(errors)


def _check_union(f: Field, v: Any, errors: List[str], file_exists: Optional[FileExists]) -> None:
    shape = _shape_of(v)
    reasons: List[str] = []
    for variant in f.type:
        (base, cons), = variant.items()
        if base != shape:
            continue
        reasons = [r for c, arg in cons.items() for r in [CONSTRAINTS[c].check(arg, v, file_exists)] if r]
        if not reasons:
            return
    errors.append(f"{f.name}: expected {type_label(f.type)}" + (f" ({'; '.join(reasons)})" if reasons else ""))


@dataclass(frozen=True)
class Template:
    """A named, versioned list of fields: ``reviewer@1``."""
    name: str
    version: int
    fields: Tuple[Field, ...]

    @property
    def id(self) -> str:
        return f"{self.name}@{self.version}"

    def field(self, name: str) -> Optional[Field]:
        return next((f for f in self.fields if f.name == name), None)


def _unknown_matches(fields: Sequence[Field]) -> List[str]:
    """One problem per field whose ``matches`` names no field of ``fields``."""
    names = {f.name for f in fields}
    return [f"{f.name}: matches unknown field {f.matches!r}"
            for f in fields if f.matches is not None and f.matches not in names]


def _unknown_summary_of(fields: Sequence[Field]) -> List[str]:
    """One problem per field whose ``summary_of`` names no field of ``fields``. Checked on definitions
    only: an item that drops the target from its own form can still be reported."""
    names = {f.name for f in fields}
    return [f"{f.name}: summary_of unknown field {f.summary_of!r}"
            for f in fields if f.summary_of is not None and f.summary_of not in names]


def merge_shared_fields(fields: Sequence[Field], shared: Sequence[Field]) -> Tuple[Field, ...]:
    """``fields`` followed by each ``shared`` field whose name they do not define themselves."""
    flds = tuple(fields)
    names = {f.name for f in flds}
    return flds + tuple(f for f in shared if f.name not in names)


# ``BUILTIN_TEMPLATES`` and ``SHARED_FIELDS`` are the built-in ``coding`` fleet's (blast/fleets/coding/),
# for use without a fleet. They are loaded on first access: ``fleet`` imports this module.
BUILTIN_TEMPLATES: Dict[str, Template]
SHARED_FIELDS: Tuple[Field, ...]
_FLEET_DERIVED = ("BUILTIN_TEMPLATES", "SHARED_FIELDS")


def _load_builtins() -> Tuple[Dict[str, Template], Tuple[Field, ...]]:
    """``(BUILTIN_TEMPLATES, SHARED_FIELDS)``, read from the fleet once and kept as module globals."""
    g = globals()
    if any(name not in g for name in _FLEET_DERIVED):
        from ..setup.fleet import builtin_coding_fleet
        fleet = builtin_coding_fleet()
        g.setdefault("BUILTIN_TEMPLATES", fleet.templates())
        g.setdefault("SHARED_FIELDS", fleet.shared_fields)
    return g["BUILTIN_TEMPLATES"], g["SHARED_FIELDS"]


def __getattr__(name: str) -> Any:
    if name in _FLEET_DERIVED:
        _load_builtins()
        return globals()[name]
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def default_template_for(role: Optional[str], templates: Optional[Mapping[str, Template]] = None) -> Optional[Template]:
    """The default form template for ``role``, or None when ``role`` has none."""
    if not isinstance(role, str) or not role:
        return None
    return (templates or _load_builtins()[0]).get(role)


def parse_template_id(ref: str) -> Tuple[str, Optional[int]]:
    """``reviewer@2`` -> ("reviewer", 2); ``reviewer`` -> ("reviewer", None)."""
    name, sep, ver = (ref or "").partition("@")
    if not name or (sep and not ver.isdigit()):
        raise ValueError(f"invalid template id {ref!r}: use name or name@version")
    return name, int(ver) if sep else None


def load_templates(config: Optional[Mapping[str, Any]] = None) -> Dict[str, Template]:
    """The built-in templates with the project's overrides applied.

    ``config`` maps a template name to ``{"version": int, "fields": [field, ...]}``; a field of an
    existing name replaces it, a new one is added, ``{"name": x, "remove": true}`` drops one. Without
    ``version`` the override bumps the built-in one by one. A name not built in defines a new template
    with no fields of its own. Every template but ``human`` keeps the shared fields (SHARED_FIELDS), last."""
    builtins, shared_fields = _load_builtins()
    out = dict(builtins)
    for name, spec in (config or {}).items():
        base = out.get(name) or Template(name, 0, ())
        by_name = {f.name: f for f in base.fields}
        check_reserved(spec.get("fields") or ())
        for raw in spec.get("fields") or ():
            if raw.get("remove"):
                by_name.pop(raw.get("name"), None)
                continue
            f = Field.from_dict(raw, schema_version=spec.get("schema_version", 1))
            by_name[f.name] = f
        version = spec.get("version", base.version + 1)
        if isinstance(version, bool) or not isinstance(version, int) or version < 1:
            raise ValueError(f"template {name!r}: version must be a positive integer")
        shared = () if name == "human" else shared_fields
        own = tuple(f for f in by_name.values() if f not in shared_fields)
        removed = {raw.get("name") for raw in spec.get("fields") or () if raw.get("remove")}
        fields = merge_shared_fields(own, tuple(f for f in shared if f.name not in removed))
        problems = _unknown_matches(fields) + _unknown_summary_of(fields)
        if problems:
            raise ValueError(f"template {name!r}: {'; '.join(problems)}")
        out[name] = Template(name, version, fields)
    return out


def get_template(ref: str, templates: Optional[Mapping[str, Template]] = None) -> Template:
    """The template ``ref`` names. A version other than the loaded one is an error: old versions
    are not kept, the item's recorded ``template_diff`` and ``template`` id say what it used."""
    name, ver = parse_template_id(ref)
    t = (templates or _load_builtins()[0]).get(name)
    if t is None:
        raise ValueError(f"unknown template {name!r}")
    if ver is not None and ver != t.version:
        raise ValueError(f"template {name!r} is at version {t.version}, not {ver}")
    return t


def _as_field(f: Union[Field, Mapping[str, Any]]) -> Field:
    return f if isinstance(f, Field) else Field.from_dict(f)


def diff_template(base: Template, custom_fields: Sequence[Union[Field, Mapping[str, Any]]]) -> Dict[str, Any]:
    """What a creator changed against ``base``: ``{"added": [field dict], "removed": [name],
    "changed": {name: {attr: [old, new]}}}``; empty keys are left out, ``{}`` means no change."""
    custom = {f.name: f for f in map(_as_field, custom_fields)}
    mine = {f.name: f for f in base.fields}
    out: Dict[str, Any] = {}
    added = [f.to_dict() for n, f in custom.items() if n not in mine]
    removed = [n for n in mine if n not in custom]
    changed: Dict[str, Dict[str, List[Any]]] = {}
    for n, f in custom.items():
        if n in mine and f != mine[n]:
            changed[n] = {a.name: [getattr(mine[n], a.name), getattr(f, a.name)] for a in dc_fields(Field)
                          if getattr(mine[n], a.name) != getattr(f, a.name)}
    for k, v in (("added", added), ("removed", removed), ("changed", changed)):
        if v:
            out[k] = v
    return out


def apply_template_diff(base: Template, diff: Mapping[str, Any]) -> Tuple[Field, ...]:
    """The fields ``diff_template`` described: ``base`` with the diff applied."""
    gone = set(diff.get("removed") or ())
    changed = diff.get("changed") or {}
    out: List[Field] = []
    for f in base.fields:
        if f.name in gone:
            continue
        if f.name in changed:
            f = replace(f, **{a: (tuple(v[1]) if a in ("options", "halt_on") else v[1]) for a, v in changed[f.name].items()})
        out.append(f)
    out.extend(Field.from_dict(d) for d in diff.get("added") or ())
    return tuple(out)


def _empty(v: Any) -> bool:
    return v is None or v == "" or v == []


def _schema_fields(spec: Union["FormSpec", Template, Sequence[Field], None]) -> Tuple[Field, ...]:
    if isinstance(spec, FormSpec):
        return tuple(spec.schema() or ())
    if isinstance(spec, Template):
        return spec.fields
    return tuple(map(_as_field, spec or ()))


def checklist_complete(spec: Union["FormSpec", Template, Sequence[Field]], values: Mapping[str, Any]) -> bool:
    """Whether a person's ticks and answers settle the form: it has a required output field, and every one is
    filled (a boolean is ticked, ``equals`` holds). A form with nothing required is never settled by ticking."""
    required = [f for f in _schema_fields(spec) if f.required and f.fill == "output" and f.type != ROLE]
    for f in required:
        v = values.get(f.name, f.value)
        if _empty(v) or (f.type == "boolean" and f.equals is None and v is not True):
            return False
        if f.equals is not None and v != f.equals:
            return False
    return bool(required)


def checklist_summary(spec: Union["FormSpec", Template, Sequence[Field]],
                      values: Mapping[str, Any]) -> Dict[str, Any]:
    """The ``{"title", "points"}`` of the REPORT a settled checklist writes, within the summary limits."""
    def clip(text: str, limit: int) -> str:
        text = " ".join(text.split())
        return text if len(text) <= limit else text[:limit - 1] + "…"

    flds = [f for f in _schema_fields(spec) if f.fill == "output" and f.type != ROLE]
    boxes = [f for f in flds if f.type == "boolean"]
    done = [f for f in boxes if values.get(f.name, f.value) is True]
    answers = [(f, values.get(f.name, f.value)) for f in flds if f.type != "boolean"]
    answers = [(f, v) for f, v in answers if not _empty(v)]
    if boxes:
        first = (done or boxes)[0]
        title = f"完成 {len(done)}/{len(boxes)} 项待办：{first.label or first.name}"
    else:
        title = "已确认：" + "，".join(f"{f.name}={v}" for f, v in answers)
    lines = [f"[x] {f.label or f.name}" for f in done]
    lines += [f"{f.name}: {v['value'] if isinstance(v, Mapping) else v}" for f, v in answers]
    title = clip(title, SUMMARY_TITLE_MAX_CHARS)
    points: List[str] = []
    room = SUMMARY_MAX_CHARS - len(title) - 40  # kept for the "N more" line
    for i, line in enumerate(lines):
        line = clip(line, SUMMARY_POINT_MAX_CHARS)
        if len(line) > room:
            points.append(f"… 另 {len(lines) - i} 项")
            break
        room -= len(line)
        points.append(line)
    return {"title": title, "points": points}


TODO_KEYS = ("id", "text", "cmd", "background", "required", "type")
TODO_TYPES = ("boolean", "text", "ref")


def todo_fields(todos: Any) -> List[Dict[str, Any]]:
    """``[{id, text, cmd?, background?, required?, type?}]`` as the person-filled fields of a checklist card:
    a to-do is a boolean field (required: must be ticked), ``type`` text / ref a value to hand back."""
    if not isinstance(todos, list) or not todos:
        raise ValueError("todos must be a non-empty JSON array")
    out: List[Dict[str, Any]] = []
    for i, todo in enumerate(todos):
        if not isinstance(todo, Mapping):
            raise ValueError(f"todos[{i}] must be an object, got {todo!r}")
        extra = sorted(set(todo) - set(TODO_KEYS))
        if extra:
            raise ValueError(f"todos[{i}]: unknown attributes {', '.join(extra)}")
        name, text, kind = todo.get("id"), str(todo.get("text") or "").strip(), todo.get("type") or "boolean"
        required = todo.get("required", True)
        if not isinstance(name, str) or not name:
            raise ValueError(f"todos[{i}]: id is required")
        if not text:
            raise ValueError(f"todos[{i}] ({name}): text is required")
        if kind not in TODO_TYPES:
            raise ValueError(f"todos[{i}] ({name}): type must be one of {', '.join(TODO_TYPES)}")
        if not isinstance(required, bool):
            raise ValueError(f"todos[{i}] ({name}): required must be true or false")
        check_reserved([name])
        fld: Dict[str, Any] = {"name": name, "type": kind, "label": text, "fill": "output",
                               "required": required}
        if kind == "boolean":
            if required:
                fld["equals"] = True
            notes = [str(todo.get("background") or "").strip()]
            cmd = str(todo.get("cmd") or "").strip()
            if cmd:
                notes.append(f"```sh\n{cmd}\n```" if "\n" in cmd or "`" in cmd else f"`{cmd}`")
            background = "\n".join(n for n in notes if n)
            if background:
                fld["background"] = background
        elif todo.get("cmd") or todo.get("background"):
            raise ValueError(f"todos[{i}] ({name}): cmd and background are for to-dos, not {kind} values")
        Field.from_dict(fld)
        out.append(fld)
    names = [f["name"] for f in out]
    if len(set(names)) != len(names):
        raise ValueError("todos: ids must be unique")
    return out


ANSWER_KEYS = ("name", "type", "label", "required", "options", "kind")


def answer_fields(raw: Any) -> List[Dict[str, Any]]:
    """``blast bb ask --output-fields``: ``[{name, type?, label?, required?, options?, kind?}]``, the values a
    card hands back, as output fields the person fills."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("output fields must be a non-empty JSON array")
    out: List[Dict[str, Any]] = []
    for i, f in enumerate(raw):
        if not isinstance(f, Mapping) or not isinstance(f.get("name"), str):
            raise ValueError(f"output fields[{i}] must be an object with a name, got {f!r}")
        extra = sorted(set(f) - set(ANSWER_KEYS))
        if extra:
            raise ValueError(f"output fields[{i}]: unknown attributes {', '.join(extra)}")
        if f.get("type") == ROLE:
            raise ValueError(f"output fields[{i}]: a person fills no role field")
        if not isinstance(f.get("required", False), bool):
            raise ValueError(f"output fields[{i}]: required must be true or false")
        check_reserved([f["name"]])
        fld = {**f, "type": f.get("type") or "text", "fill": "output"}
        try:
            Field.from_dict(fld)
        except TypeError as e:
            raise ValueError(f"output fields[{i}]: {e}")
        out.append(fld)
    return out


def core_values(schema: Union[Template, Sequence[Union[Field, Mapping[str, Any]]]],
                values: Mapping[str, Any]) -> Dict[str, Any]:
    """``{name: value}`` of the schema's ``core`` fields that ``values`` fills, in schema order."""
    flds = schema.fields if isinstance(schema, Template) else map(_as_field, schema)
    return {f.name: values[f.name] for f in flds if f.core and not _empty(values.get(f.name))}


def _text_warnings(f: Field, v: str, warnings: Optional[List[str]]) -> None:
    s = v.strip()
    if len(s) > PROSE_WALL_CHARS and not _STRUCTURED_TEXT_RE.search(s):
        if warnings is not None:
            warnings.append(
                f"{f.name}: long prose wall ({len(s)} chars without bullets or headings); "
                "prefer bold-lead bullets (`- **Point** — detail`) and nested sub-bullets")
    elif len(s) < STUB_POINTER_CHARS and _STUB_POINTER_RE.search(s):
        if warnings is not None:
            warnings.append(
                f"{f.name}: looks like a 'see attached' stub; put the full content in the field itself "
                "(a <NAME> section of `--form -`)")


def _check_scalar(f: Field, v: Any, errors: List[str], warnings: Optional[List[str]] = None,
                  file_exists: Optional[FileExists] = None, spill: bool = False) -> None:
    if spill and f.is_union and isinstance(v, str) and text_too_long(f, v):
        _text_warnings(f, v, warnings)  # the caller stores it as a file, which the union accepts
    elif f.is_union:
        n = len(errors)
        _check_union(f, v, errors, file_exists)
        if len(errors) == n and isinstance(v, str):
            _text_warnings(f, v, warnings)
    elif f.type == "text":
        if isinstance(v, str):
            _text_warnings(f, v, warnings)
        elif _shape_of(v) != "file":
            errors.append(f"{f.name}: expected text")
        else:
            why = _exists_in("refs", v, file_exists)
            if why:
                errors.append(f"{f.name}: {why}")
    elif f.type == "choice":
        if f.allow_other and isinstance(v, str) and v.strip():
            return  # Other: the free text is the answer
        if v not in f.options:
            errors.append(f"{f.name}: {v!r} is not one of {', '.join(f.options)}")
    elif f.type == "number":
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            errors.append(f"{f.name}: expected a number")
    elif f.type == "boolean":
        if not isinstance(v, bool):
            errors.append(f"{f.name}: expected a boolean")
    elif f.type == "ref":
        if not isinstance(v, str) or not v.strip():
            errors.append(f"{f.name}: expected a {f.kind or 'reference'} as text")
        elif f.kind == "url" and not _URL_RE.match(v):
            errors.append(f"{f.name}: {v!r} is not an http(s) url")
        elif f.kind == "pr" and not _PR_RE.match(v):
            errors.append(f"{f.name}: {v!r} is not a pull request url or number")


def validate_form(schema: Union[Template, Sequence[Field]], values: Mapping[str, Any], *, filler: str,
                  complete: bool = True, file_exists: Optional[FileExists] = None, spill: bool = False
                  ) -> Tuple[Dict[str, Any], List[str]]:
    """Check ``values`` as written by ``filler`` against ``schema``; returns ``(form, warnings)`` where
    ``form`` is the schema's prefilled values overlaid with ``values``.

    - unknown fields, wrong types, values outside a choice's options: error;
    - an output provider writes an input field, or a locked field is changed from its prefilled value: error;
    - when ``complete`` (a report, not an input provider's draft), every ``required`` field the filler is to
      fill and nobody filled: error;
    - a text field's file value, or a union field's value that no variant accepts (``file_exists`` checks
      ``exists_in``): error. ``spill``: the caller saves each ``text_too_long`` string as a file, so a
      union field's long text is not refused;
    - a ``matches`` naming no field of the schema: error;
    - when ``complete``, a filled value of the filler's that differs from the non-empty value of its
      ``matches`` field, or from its ``equals``: error.
    Raises FormRejected listing every error."""
    filler = _LEGACY_FILLERS.get(filler, filler)
    if filler not in FILLERS:
        raise ValueError(f"filler must be one of {', '.join(FILLERS)}, got {filler!r}")
    flds = schema.fields if isinstance(schema, Template) else tuple(schema)
    by_name = {f.name: f for f in flds}
    errors: List[str] = _unknown_matches(flds)
    warnings: List[str] = []
    form: Dict[str, Any] = {f.name: f.value for f in flds
                            if f.value is not None and (f.type != ROLE or filler == "input")}
    bad: set = set()
    for name, v in values.items():
        f = by_name.get(name)
        bad.add(name)
        if name in RESERVED_FIELDS:
            errors.append(_reserved_msg(name))
            continue
        if f is None:
            errors.append(f"{name}: not a field of this form")
            continue
        if f.type == ROLE:
            if filler != "input":
                errors.append(f"field {name!r} is resolved by role {f.role!r}, not filled directly")
            elif v is None:
                form[name] = {ROLE: None}  # switched off for this item
            elif f.options:
                if isinstance(v, str):
                    v = v.removeprefix("role:")
                if isinstance(v, str) and v in f.options:
                    form[name] = v
                else:
                    errors.append(f"{name}: expected null or one of {', '.join(f.options)}")
            elif (isinstance(v, Mapping) and set(v) == {ROLE}
                  and (v[ROLE] is None or (isinstance(v[ROLE], str) and v[ROLE] not in ("", "none")))):
                form[name] = dict(v)
            else:
                errors.append(f'{name}: input providers prefill null or {{"role": "<role>"}}, got {v!r}')
            continue
        if f.multi and v is not None and not isinstance(v, list):
            errors.append(f"{name}: expected a list")
            continue
        if _empty(v):
            bad.discard(name)
            continue
        setting_default = filler == "input" and f.default is not None and f.value == f.default
        if f.is_locked and name in form and form[name] != v and not setting_default:
            errors.append(f"{name}: locked, it was set to {form[name]!r}")
            continue
        if filler != "input" and f.fill != filler and not (name in form and form[name] == v):
            errors.append(f"{name}: filled by {f.fill}, not by {filler}")
            continue
        items = v if f.multi else [v]
        n_before = len(errors)
        for one in items:
            _check_scalar(f, one, errors, warnings, file_exists, spill)
        if len(errors) == n_before:
            form[name] = v
            bad.discard(name)
    if complete:
        for f in flds:
            if f.fill != filler or f.name in bad:
                continue
            v = form.get(f.name)
            # an empty or unknown target is nothing to compare with
            target = form.get(f.matches) if f.matches in by_name else None
            if _empty(v):
                if not f.required:
                    continue
                if not _empty(target):
                    hint = f" (must match {f.matches}={target!r})"
                elif f.equals is not None:
                    hint = f" (must be {f.equals!r})"
                else:
                    hint = ""
                errors.append(f"{f.name}: required, missing{hint}")
                continue
            if not _empty(target) and v != target:
                errors.append(f"{f.name}: {v!r} does not match {f.matches} ({target!r})")
            if f.equals is not None and v != f.equals:
                errors.append(f"{f.name}: must be {f.equals!r}, got {v!r}")
    if errors:
        raise FormRejected(errors)
    return form, warnings


def prefill_schema(schema: Union[Template, Sequence[Field]], values: Mapping[str, Any]) -> Tuple[Field, ...]:
    """Validate input-prefilled ``values`` against ``schema`` and bind them onto its fields."""
    flds = schema.fields if isinstance(schema, Template) else tuple(schema)
    if not values:
        return flds
    filled, _ = validate_form(flds, values, filler="input", complete=False)
    return tuple(replace(f, value=filled[f.name]) if f.name in filled else f for f in flds)


def apply_form_defaults(fields: Sequence[Field], defaults: Optional[Mapping[str, Any]]) -> Tuple[Field, ...]:
    """``fields`` with ``defaults`` bound onto input fields that have no value yet. A key that
    names no such field, or an empty default, is ignored."""
    flds = tuple(fields)
    given = defaults or {}
    values = {f.name: given[f.name] for f in flds
              if f.fill == "input" and _empty(f.value) and not _empty(given.get(f.name))}
    # a prefilled "" or [] is no value: clear it, or prefill_schema reads it as locked
    flds = tuple(replace(f, value=None) if f.name in values else f for f in flds)
    return prefill_schema(flds, values)


def locked_inputs(fields: Sequence[Field]) -> List[Dict[str, Any]]:
    """The set input fields with values, serialized as ``to_dict()``."""
    return [f.to_dict() for f in fields if f.fill == "input" and f.type != ROLE and not _empty(f.value)]


Next = Union[None, str, List[str]]


def _norm_next(n: Any) -> Next:
    if n is None or n == "" or n == []:
        return None
    if isinstance(n, str):
        return [n]
    if isinstance(n, (list, tuple)) and all(isinstance(x, str) and x for x in n):
        return list(n)
    raise ValueError(f"next must be a key, a list of keys or empty, got {n!r}")


def resolve_next_value(default_next: Any, form_values: Mapping[str, Any], explicit_next: Any = None) -> Next:
    """The ``next`` a report takes effect with: a list of sibling keys (or ``["done"]``), or None for
    empty (the harness wakes the planner, or a flow waits for a person).

    ``explicit_next`` wins when given; None means not given, while ``""`` or ``[]`` says empty on
    purpose. Otherwise the creator's ``default_next``: a key or list of keys, or a mapping
    ``{choice value: next}`` looked up by the form's choice answer (``{pass: merge, fail: null}``).
    A mapping is read against the form's values: the first one equal to a key of the mapping picks
    the entry; no match is empty."""
    if explicit_next is not None:
        return _norm_next(explicit_next)
    if isinstance(default_next, Mapping):
        for v in form_values.values():
            if isinstance(v, str) and v in default_next:
                return _norm_next(default_next[v])
        return _norm_next(default_next["default"]) if "default" in default_next else None
    return _norm_next(default_next)


@dataclass(frozen=True)
class FormSpec:
    """Bind the two ITEM form sections through the same schema as legacy ``form`` records.

    A custom schema declares fields. A template stores only creator prefills beside its diff.
    ``split`` upgrades legacy records in memory. ``combine`` reconstructs the binding payload.
    """
    template: Optional[str]
    diff: Optional[Mapping[str, Any]]
    form: Any  # the stored value, as is
    is_custom: bool
    role: Optional[str] = None

    @classmethod
    def parse(cls, template: Optional[str], template_diff: Optional[Mapping[str, Any]], form: Any,
              role: Optional[str] = None) -> "FormSpec":
        return cls(template, template_diff, form, isinstance(form, Mapping) and "fields" in form, role)

    @staticmethod
    def combine(input_form: Any, output_form: Any) -> Optional[Dict[str, Any]]:
        """Read the two ITEM sections into the binding format shared with legacy records."""
        fields: Dict[str, Dict[str, Any]] = {}
        values: Dict[str, Any] = {}
        version = None
        for direction, section in (("input", input_form), ("output", output_form)):
            if section is None:
                continue
            if not isinstance(section, Mapping) or set(section) - {"schema_version", "fields", "values"}:
                raise ValueError(f"{direction}_form must be an object with fields or values")
            raw, bound = section.get("fields", []), section.get("values", {})
            if not isinstance(raw, list):
                raise ValueError(f"{direction}_form.fields must be a list of fields")
            if not isinstance(bound, Mapping):
                raise ValueError(f"{direction}_form.values must be an object")
            if values.keys() & bound.keys():
                raise ValueError("the same value cannot be bound in both input_form and output_form")
            values.update(bound)
            if raw:
                current = section.get("schema_version", 1)
                if version is not None and current != version:
                    raise ValueError("input_form and output_form must use the same schema_version")
                version = current
            for field in raw:
                if not isinstance(field, Mapping) or not isinstance(field.get("name"), str):
                    raise ValueError(f"{direction}_form field needs a name")
                name = field["name"]
                if name in fields:
                    raise ValueError(f"duplicate form field {name!r}")
                if field.get("fill", direction) != direction:
                    raise ValueError(f"{name}: fill conflicts with {direction}_form")
                fields[name] = {**field, "fill": direction}
                if direction == "input":
                    fields[name]["locked"] = True
        if not fields:
            if any(section and "fields" in section for section in (input_form, output_form)):
                raise ValueError("form.fields must be a non-empty list of fields")
            return values or None  # template prefills
        if version == 2:
            return {"schema_version": 2, "fields": list(fields.values()), "values": values}
        if version != 1:
            raise ValueError(f"unknown form schema version {version!r}")
        for name, value in values.items():
            if name not in fields:
                raise ValueError(f"{name}: not a field of this form")
            if fields[name].get("value", value) != value:
                raise ValueError(f"{name}: conflicting prefilled values")
            fields[name]["value"] = value
        return FormSpec.custom_wire(list(fields.values()))

    def split(self) -> Tuple[Optional[Dict[str, Any]], Optional[Dict[str, Any]]]:
        """Store only declared fields and explicit prefills. Template definitions stay in the fleet."""
        if not self.is_custom:
            return ({"values": self.form} if self.form is not None else None), None
        try:
            fields, values = self.schema(), self.prefilled()
        except ValueError:
            # Keep malformed legacy data readable. Binding still refuses invalid definitions.
            return None, self.form
        sections: Dict[str, Dict[str, Any]] = {"input": {}, "output": {}}
        for field, raw in zip(fields or (), self.form["fields"]):
            definition = {**raw, "fill": field.fill}
            definition.pop("value", None)
            if field.locked is None:
                definition.pop("locked", None)
            section = sections[field.fill]
            section.setdefault("fields", []).append(definition)
            if self.form.get("schema_version") == 2:
                section["schema_version"] = 2
            if field.name in values:
                target = sections["input"] if field.type == ROLE else section
                target.setdefault("values", {})[field.name] = values[field.name]
        return sections["input"] or None, sections["output"] or None

    @staticmethod
    def custom_wire(fields: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
        """The stored ``form`` of a custom schema; the field dicts are kept as given."""
        return {"fields": list(fields)}

    @property
    def conflicts(self) -> bool:
        """A custom schema beside a ``template`` / ``template_diff``, which it would silently override."""
        return self.is_custom and bool(self.template or self.diff)

    def schema(self, templates: Optional[Mapping[str, Template]] = None) -> Optional[Tuple[Field, ...]]:
        fields = self._bound_fields(templates)
        if self.role != "human" or not fields:
            return fields
        # Early human cards omitted locked=False on unbound questions. Explicitly
        # locked fields and bound context stay inputs. Field maps legacy person to unlocked input.
        return tuple(replace(f, fill="output", locked=None)
                     if f.fill == "input" and (f.locked is False or (f.locked is None and f.value is None))
                     else f for f in fields)

    def _bound_fields(self, templates: Optional[Mapping[str, Template]]) -> Optional[Tuple[Field, ...]]:
        """The custom fields, else the template's with the diff and prefilled values applied; None when
        there is neither. ValueError says what does not read."""
        if self.is_custom:
            raw = self.form.get("fields")
            if not isinstance(raw, list) or not raw:
                raise ValueError("form.fields must be a non-empty list of fields")
            try:
                version = self.form.get("schema_version", 1)
                values = self.prefilled()
                if version == 1 and values:
                    # v1 embeds prefills in the declaration. Bind them through the same
                    # type and delegation checks as v2, before inputs become locked.
                    raw = [{k: v for k, v in f.items() if k != "value"} for f in raw]
                fields = tuple(Field.from_dict(f, schema_version=version) for f in raw)
                return prefill_schema(fields, values)
            except (TypeError, ValueError, AttributeError, KeyError) as e:
                raise ValueError(f"invalid form field: {e}")
        if not self.template:
            return None
        try:
            fields = apply_template_diff(get_template(self.template, templates), self.diff or {})
        except TypeError as e:
            raise ValueError(str(e))
        if isinstance(self.form, Mapping) and self.form:
            try:
                fields = prefill_schema(fields, self.form)
            except ValueError as e:
                raise ValueError(f"invalid prefilled form values: {e}")
        return fields

    def prefilled(self) -> Dict[str, Any]:
        """The values prefilled on the stored form, by field name."""
        if self.is_custom:
            if self.form.get("schema_version") == 2:
                values = self.form.get("values", {})
                if not isinstance(values, Mapping):
                    raise ValueError("form.values must be an object")
                return dict(values)
            return {f["name"]: f["value"] for f in self.form.get("fields") or ()
                    if "value" in f and (f["value"] is not None or f.get("type") == ROLE)}
        return dict(self.form or {})

    def with_values(self, taken: Mapping[str, Any]) -> Dict[str, Any]:
        """The stored ``form`` with ``taken`` ({field: value}) written into it, in its own shape."""
        form = dict(self.form or {})
        if self.is_custom and form.get("schema_version") == 2:
            form["values"] = {**self.prefilled(), **taken}
        elif self.is_custom:
            form["fields"] = [{**f, "value": taken[f["name"]]} if f["name"] in taken else f for f in form["fields"]]
        else:
            form.update(taken)
        return form

    def reserved_names(self) -> List[Any]:
        """Every field name a creator introduces: custom fields, prefilled keys, ``template_diff.added``."""
        names: List[Any] = []
        if isinstance(self.form, Mapping):
            if self.is_custom:
                names += list(self.form.get("fields") or ())
            names += [k for k in self.form if not (self.is_custom and k == "fields")]
        if isinstance(self.diff, Mapping):
            names += list(self.diff.get("added") or ())
        return [f.get("name") if isinstance(f, Mapping) else f for f in names]
