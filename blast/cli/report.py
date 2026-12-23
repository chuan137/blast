"""blast CLI: report commands (split out of blast/cli/__init__.py)."""
from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from blast.core.forms import Field

from ..core import (
    BlastEngine,
    TaskExistsError,
    evidence,
)
from ..agents.traits import default_role_traits
from ..core.common import (
    item_headline, parse_ref, summary_title,
)
from ..core.forms import FormSpec, default_template_for, parse_form_doc, answer_fields, todo_fields
from ..core.items import (
    in_comment_turn,
    DROP,
    HUMAN_ROLE,
    ITEM,
    RETRY,
    Item,
    ItemRejected,
    RoleTraits,
    item_schema,
    report_schema,
    items_of,
)


from .common import CliError, _agent_run, _author, _derive_key, _read_stdin, _refs, _resolve_task, _split_ids, _summary, _tags, _text, _via
from .views import _checklist_lines, _emit, _env_item, _item_hint, _roles, _wrote, _wrote_item


def _check_flow_arg(args) -> None:
    """``--flow`` names a registered flow. The registry is filled by
    importing the modules in $BLAST_FLOWS, the same ones the server imports."""
    if args.flow is None:
        return
    from ..harness.flowspec import FLOWS, FLOWS_ENV, load_flow_modules
    try:
        modules = load_flow_modules()
    except ImportError as e:
        raise CliError(f"cannot import the flow modules in ${FLOWS_ENV}: {e}")
    if args.flow not in FLOWS:
        known = ", ".join(sorted(FLOWS)) or "none"
        where = f"the modules in ${FLOWS_ENV} ({', '.join(modules)})" if modules else f"${FLOWS_ENV} is not set"
        raise CliError(f"no flow is registered as {args.flow!r} (registered: {known}; {where}). Name the "
                       f"modules that register your flows in ${FLOWS_ENV}, for this command and the server.")


def _check_worktree_arg(args, eng: BlastEngine) -> None:
    """Resolve ``args.worktree`` (None = on) to a bool: a project without a git root falls back to the checkout,
    with a warning on stderr."""
    if getattr(args, "worktree", None) is False:
        return
    from ..harness.worktree import is_git_worktree
    roots = list(eng.project.roots) if eng.project is not None else []
    args.worktree = bool(roots) and is_git_worktree(roots[0])
    if not args.worktree:
        why = f"project root {roots[0]} is not a git work tree" if roots else "there is no project root"
        print(f"warning: no worktree, because {why}: the task runs in the project directory. "
              "If that is intended, pass --no-worktree to drop this warning.", file=sys.stderr)


def cmd_declare(args, eng: BlastEngine) -> None:
    if args.running and os.environ.get("BLAST_ITEM"):
        raise CliError("an item run cannot start a task: declare it without --running (a draft a person starts)")
    _check_flow_arg(args)
    _check_worktree_arg(args, eng)
    author = _author(args, "human")
    try:
        eid = eng.declare_task(
            None, title=args.title, goal=_text(args.goal) or "",
            constraints=args.constraint,
            author=author,
            refs=_refs(eng, args.ref),
            tags=_tags(args.tag),
            run="running" if args.running else None, max_cost_usd=args.max_cost,
            approve=args.approve, flow=args.flow, worktree=args.worktree,
            via=_via(args, author),
        )
    except (TaskExistsError, ValueError) as e:
        raise CliError(str(e))
    tid = re.split(r"[.#]", eid, maxsplit=1)[0]
    _wrote(args, eng, tid, eid, [f"task {tid}: {args.title}"], show_next=False)


def _learnings(args) -> List[Dict[str, Any]]:
    items = [{"summary": _text(s), "category": "decision"} for s in args.learning or []]
    if not all(it["summary"] for it in items):
        raise CliError("every learning needs a summary")
    return items


def _learning_source(learnings: List[Dict[str, Any]], task: str, item: Optional[str] = None) -> None:
    from ..memory.freshness import memory_source

    source = memory_source(os.getcwd(), task=task, item=item)
    if not source:
        return
    for learning in learnings:
        payload = dict(learning.get("payload") or {})
        payload["source"] = source
        learning["payload"] = payload
        if not learning.get("repo") and source.get("repo"):
            learning["repo"] = Path(source["repo"]).name


def _new_tasks(eng: BlastEngine, before: set) -> List[Dict[str, Any]]:
    tasks = eng.get_blackboard_state()["tasks"]
    return [t for k, t in tasks.items() if k not in before]


def cmd_resolve(args, eng):
    _refuse_attach(args, "resolve")
    tid = _resolve_task(eng, args.task)
    learnings = _learnings(args)
    _learning_source(learnings, tid, os.environ.get("BLAST_ITEM"))
    doc = _doc_arg(args, ["summary", "notes"])
    text = _text(args.summary) if args.summary is not None else doc.get("summary")
    eid = eng.resolve_task(
        tid, _summary(text, args.point), outcome=args.outcome.upper(),
        learnings=learnings or None, refs=_refs(eng, args.ref), author=_author(args, "human"), notes=doc.get("notes"),
    )
    extra = [f"learnings -> long-term memory: {len(learnings)}"] if learnings else []
    _wrote(args, eng, tid, eid, extra)


ITEM_FIELDS = ("key", "input_prompt", "input_form", "output_form", "title", "goal", "constraints", "refs", "role", "model", "after", "max_attempts", "group",
               "parent", "next", "template", "template_diff", "form", "staged")

FORM_ITEM_FIELDS = ITEM_FIELDS


def _json_source(value: str, flag: str) -> Any:
    if value == "-" or value.startswith("@") or value.lstrip().startswith(("[", "{")):
        raw = _text(value)
    else:
        path = Path(value).expanduser()
        if not path.is_file():
            raise CliError(f"{flag}: no such file {path} (pass JSON inline, a file, or - for stdin)")
        raw = path.read_text(encoding="utf-8")
    try:
        return json.loads(raw or "")
    except json.JSONDecodeError as e:
        raise CliError(f"{flag} is not valid JSON: {e}")


def _items_arg(value: str, fields=FORM_ITEM_FIELDS, flag: str = "--items") -> List[Dict[str, Any]]:
    """--items (or --child): a JSON array of item objects, inline, from a file (a path or @path), or "-" for
    stdin. Only the fields allowed by ``fields`` are accepted."""
    items = _json_source(value, flag)
    if isinstance(items, list) and not items:
        raise CliError(f"{flag} is an empty array: leave {flag} out, or list the items to add")
    if not isinstance(items, list):
        raise CliError(f"{flag} must be a JSON array of item objects: "
                       "[{\"key\": ..., \"input_prompt\": ..., \"role\": ..., \"next\": ...}]")
    for i, it in enumerate(items):
        if not isinstance(it, dict):
            raise CliError(f"{flag}[{i}] must be an object with key, input_prompt and role, got {it!r}")
        name = it.get("key") or f"#{i}"
        if "payload" in it:
            raise CliError(f"{flag}: item {name!r} has a payload; an item has none: say what it is for in "
                           "input_prompt")
        extra = sorted(set(it) - set(fields))
        if extra:
            raise CliError(f"{flag}: item {name!r} has unknown field(s) {', '.join(extra)}; "
                           f"an item has {', '.join(fields)}")
        missing = []
        if not it.get("key"):
            missing.append("key")
        if not it.get("input_prompt") and not it.get("title"):
            missing.append("input_prompt (or a legacy title)")
        if "role" not in it or (it["role"] is not None and not it["role"]):
            missing.append("role")
        if missing:
            raise CliError(f"{flag}: item {name!r} needs {', '.join(missing)}")
        after = it.get("after", [])
        if not isinstance(after, list) or not all(isinstance(a, str) and a for a in after):
            raise CliError(f"{flag}: item {name!r}: after must be a list of item keys, got {after!r}")
        cons = it.get("constraints", [])
        if not isinstance(cons, list) or not all(isinstance(c, str) for c in cons):
            raise CliError(f"{flag}: item {name!r}: constraints must be a list of strings, got {cons!r}")
        refs = it.get("refs", [])
        if not isinstance(refs, list):
            raise CliError(f"{flag}: item {name!r}: refs must be a list, got {refs!r}")
        try:  # shorthand strings are typed here, at the write boundary
            it["refs"] = [parse_ref(r) if isinstance(r, str) else r for r in refs]
        except ValueError as e:
            raise CliError(f"{flag}: item {name!r}: {e}")
        if not it["refs"]:
            del it["refs"]
    return items


def _check_available(items: List[Dict[str, Any]], roles: Dict[str, RoleTraits],
                     eng: Optional[BlastEngine] = None, tid: Optional[str] = None) -> None:
    """A role the board knows but this server does not run ($BLAST_PLAN_ROLES): refuse it with
    the roles that do run, before the engine calls it unknown."""
    known = eng.task_fleet(tid).role_traits() if eng is not None else default_role_traits()
    for it in items:
        role = it.get("role")
        if role not in roles and role in known:
            raise ItemRejected(f"item {it.get('key')!r}: role {role!r} does not run on this server "
                               f"(roles: {', '.join(sorted(roles))})")


def _report_effects(eng: BlastEngine, tid: str, eid: str) -> List[str]:
    """What a director REPORT wrote with it: added items, retries, drops, the close."""
    entries = eng.get_blackboard_state()["tasks"][tid]["entries"]
    idx = next(i for i, e in enumerate(entries) if e.get("id") == eid)
    after = entries[idx + 1:]
    added = [e["key"] for e in after if e.get("action") == ITEM]
    retried = [e["item"] for e in after if e.get("action") == RETRY]
    dropped = [k for e in after if e.get("action") == DROP for k in e.get("keys") or []]
    closed = next((e for e in after if e.get("action") == "RESOLVE_TASK"), None)
    out = []
    if added:
        out.append(f"added items: {', '.join(added)}")
    if retried:
        out.append(f"retried: {', '.join(retried)}")
    if dropped:
        out.append(f"dropped: {', '.join(dropped)}")
    if closed:
        out.append(f"task closed ({closed.get('outcome')})")
    return out


def _doc_example(command: str, field: str = "notes") -> str:
    """A complete ``blast bb <command> --form -`` call, for the hints about removed arguments."""
    return "\n".join([f"blast bb {command} --form - <<'EOF'", "<summary>", "<TITLE>", "- <POINT>", "</summary>",
                      f"<{field}>", "<TEXT>", f"</{field}>", "EOF"])


def _refuse_attach(args, command: str) -> None:
    if args.attach is not None:
        raise CliError("--attach is gone: put long text in a field of the form (<notes> where it has one), and "
                       "cite a file already under refs/ with --ref PATH. Write:\n" + _doc_example(command))


def _doc_arg(args, names: List[str]) -> Dict[str, str]:
    """``--form -``: the sections of the form document on stdin ({} without --form)."""
    if args.form is None:
        return {}
    if args.form != "-":
        raise CliError("--form reads the document from stdin: pass --form - (with a quoted heredoc)")
    try:
        return parse_form_doc(_read_stdin(), names)
    except ValueError as e:
        raise CliError(f"--form: {e} (nothing was written)")


def _doc_value(f: Field, text: str) -> Any:
    """A document section as the field's value, by its type: a number or a boolean when it reads as one
    (else the text, which validation refuses), a multi field one value per line, anything else the text."""
    def one(v: str) -> Any:
        if f.type == "number" and re.fullmatch(r"-?(0|[1-9]\d*)(\.\d+)?", v):
            return json.loads(v)
        if f.type == "boolean" and v.lower() in ("true", "false"):
            return v.lower() == "true"
        return v

    if f.multi:
        return [one(x.strip()) for x in text.split("\n") if x.strip()]
    return text if f.is_union or f.type == "text" else one(text.strip())


def _report_doc(args, eng: BlastEngine, tid: str, key: str) -> Dict[str, Any]:
    """The report's form document: ``summary`` and the item's fields, typed by its schema."""
    if args.form is None:
        return {}
    item = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
    if item is None:
        raise CliError(f"no item {key!r} on task {tid}")
    fields = {f.name: f for f in report_schema(item, eng.task_templates(tid), eng.form_defaults()) or ()}
    doc = _doc_arg(args, ["summary", *fields])
    return {name: text if name == "summary" else _doc_value(fields[name], text) for name, text in doc.items()}


def _form_arg(args, command: Optional[str] = "report") -> Dict[str, Any]:
    """The form given as arguments: ``--form-json`` (an object, inline, @file or -) then ``--field k=v``
    (repeatable; the value is text, or JSON when it parses to a list or number). ``command`` takes
    --form - (None: ``bb add``, which does not): the hint for a removed ``NAME=-`` / ``NAME=@FILE``."""
    form: Dict[str, Any] = {}
    if getattr(args, "form_json", None):
        try:
            data = json.loads(_text(args.form_json) or "")
        except json.JSONDecodeError as e:
            raise CliError(f"--form-json is not valid JSON: {e}")
        if not isinstance(data, dict):
            raise CliError("--form-json must be a JSON object {field: value}")
        form.update(data)
    for pair in getattr(args, "field", None) or []:
        name, eq, value = pair.partition("=")
        name = name.strip()
        if not eq or not name:
            raise CliError(f"--field {pair!r}: write NAME=VALUE")
        v: Any = value
        if value == "-" or (value.startswith("@") and len(value) > 1):
            old = "NAME=-" if value == "-" else "NAME=@FILE"
            if command is None:
                hint = (f"pass --field {name}=TEXT, or the whole object:\n"
                        f"blast bb add TITLE --role ROLE --form-json - <<'EOF'\n{{\"{name}\": \"<TEXT>\"}}\nEOF")
            else:
                hint = f"write the text as a <{name}> section:\n{_doc_example(command, name)}"
            raise CliError(f"--field {name}={value}: --field {old} is gone; {hint}")
        if value.startswith(("[", "{")) or re.fullmatch(r"-?\d+(\.\d+)?", value):
            try:
                v = json.loads(value)
            except json.JSONDecodeError:
                v = value
        form[name] = v
    return form


def _parse_booleans(args, form: Dict[str, Any], fields: Mapping[str, Field]) -> None:
    """``--field NAME=true|false`` (any case) as a bool where the field NAME is boolean; every other
    field keeps its text, and --form-json brings JSON booleans of its own."""
    for pair in getattr(args, "field", None) or []:
        name = pair.partition("=")[0].strip()
        value = form.get(name)
        if name in fields and fields[name].type == "boolean" and isinstance(value, str):
            word = value.strip().lower()
            if word in ("true", "false"):
                form[name] = word == "true"


def _new_item_fields(eng: BlastEngine, item: Mapping[str, Any], form: Mapping[str, Any],
                     tid: Optional[str] = None) -> Dict[str, Field]:
    """The fields of an item being added, by name: its custom schema, else its template's ({} when
    neither reads; adding the item then reports why)."""
    try:
        # the schema alone: the values in ``form`` are still raw text, so only a custom schema is read from it
        custom = FormSpec.parse(None, None, form).is_custom
        new = Item.from_record({**item, "form": form if custom else None})
        templates = None if custom else eng.task_templates(tid)
        if not custom and not new.template:
            base = default_template_for(new.role, templates)
            new = replace(new, template=base.id if base is not None else None)
        flds = item_schema(new, templates) or ()
    except (TypeError, ValueError):  # ItemRejected is a ValueError
        return {}
    return {f.name: f for f in flds}


def _report_fields(eng: BlastEngine, tid: str, key: str) -> Dict[str, Field]:
    """The fields of the item's report form by name ({} when it has none)."""
    item = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
    try:
        schema = report_schema(item, eng.task_templates(tid), eng.form_defaults()) if item is not None else None
    except ItemRejected:
        schema = None
    return {f.name: f for f in schema or ()}


def _next_arg(value: Optional[str]) -> Any:
    """--next: None when not given, "" to leave it empty on purpose, a key or ``done``, or keys separated by commas."""
    if value is None:
        return None
    keys = [k.strip() for k in value.split(",") if k.strip()]
    return keys if len(keys) > 1 else (keys[0] if keys else "")


def _add_next_arg(value: Optional[str]) -> Any:
    """--next on `blast bb add`: a key, comma-separated keys, ``done``, a JSON mapping/list, or empty."""
    if value is None:
        return None
    s = value.strip()
    if not s:
        return None
    if s.startswith(("{", "[")):
        try:
            return json.loads(s)
        except json.JSONDecodeError as e:
            raise CliError(f"--next is not valid JSON: {e}")
    return _next_arg(s)


def _warn_duplicate(eng: BlastEngine, tid: str, summary: Dict[str, Any]) -> None:
    """A summary whose title is the item's title, an action name or a record id repeats what the
    board shows already (docs/design/work-item-forms.md §6.1): warn on stderr, write it anyway."""
    first = summary_title(summary).strip().lower()
    t = eng.get_blackboard_state()["tasks"][tid]
    titles = {it.title.strip().lower() for it in items_of(t["entries"]).values() if it.title}
    actions = {"report", "reported", "blocked", "yield", "yielded", "reply", "replied", "item", "done"}
    word = re.split(r"[\s:,.\-–—]+", first, maxsplit=1)[0] if first else ""
    if (first in titles or word in actions or re.match(r"^(t\d+[.#]\d+|e_[0-9a-z]+)\b", first)
            or any(first.startswith(x) for x in titles if len(x) > 12)):
        print("warning: the summary repeats the title, an action name or a record id the board shows already; "
              "start with what happened and what comes next", file=sys.stderr)


def _last_yield(eng: BlastEngine, tid: str, key: str) -> Optional[str]:
    entries = eng.get_blackboard_state()["tasks"][tid]["entries"]
    return next((e["id"] for e in reversed(entries) if e.get("action") == "YIELD" and e.get("item") == key), None)


def cmd_yield(args, eng):
    """The running item hands sub-items to the harness and waits: its session is resumed with their forms."""
    tid = _resolve_task(eng, args.task)
    key = args.item or _env_item(eng, tid, args.task)
    if not key:
        raise CliError("blast bb yield needs --item KEY (an item run has it in $BLAST_ITEM)")
    if in_comment_turn():
        raise CliError("blast bb yield is refused in a comment turn: it writes nothing to the board", code=3)
    roles = _roles(eng, tid)
    items = _items_arg(args.items, FORM_ITEM_FIELDS, "--items")
    _check_available(items, roles, eng, tid)
    keys = eng.yield_items(tid, key, items, roles=roles,
                           summary=_summary(_text(args.summary), args.point, required=False),
                           author=_author(args), agent_run=_agent_run())
    _wrote(args, eng, tid, _last_yield(eng, tid, key),
           [f"yielded: {', '.join(keys)}; end the run now: you resume in this session with their forms."], item=key)


def questions_to_fields(raw: Any) -> List[Dict[str, Any]]:
    """``blast bb ask --questions``: a JSON array of ``{id, text, background, options: [{value, note}],
    recommended, allow_other}`` compiled to the person-filled choice fields of the card's form. Every
    question needs its background and at least two options; ``allow_other`` defaults to true."""
    if not isinstance(raw, list) or not raw:
        raise CliError("--questions must be a non-empty JSON array of questions")
    fields: List[Dict[str, Any]] = []
    for i, q in enumerate(raw):
        if not isinstance(q, dict):
            raise CliError(f"--questions[{i}] must be an object, got {q!r}")
        extra = sorted(set(q) - {"id", "text", "background", "options", "recommended", "allow_other"})
        if extra:
            raise CliError(f"--questions[{i}]: unknown attributes {', '.join(extra)}")
        qid = q.get("id") or ""
        if not str(q.get("text") or "").strip():
            raise CliError(f"--questions[{i}] ({qid or '?'}): text is required")
        if not str(q.get("background") or "").strip():
            raise CliError(f"--questions[{i}] ({qid or '?'}): background is required: say why it is asked, with evidence (file:line)")
        opts = q.get("options")
        if not isinstance(opts, list) or len(opts) < 2:
            raise CliError(f"--questions[{i}] ({qid or '?'}): give at least two options")
        values: List[str] = []
        notes: Dict[str, str] = {}
        for o in opts:
            v, n = (o, "") if isinstance(o, str) else ((o.get("value"), o.get("note") or "") if isinstance(o, dict) else (None, ""))
            if not isinstance(v, str) or not v.strip():
                raise CliError(f"--questions[{i}] ({qid or '?'}): an option is a text or {{value, note}}, got {o!r}")
            values.append(v)
            if n:
                notes[v] = str(n)
        rec = q.get("recommended")
        if rec not in values:
            raise CliError(f"--questions[{i}] ({qid or '?'}): recommended must be one of the options")
        fld: Dict[str, Any] = {"name": qid, "type": "choice", "label": str(q["text"]).strip(),
                               "background": str(q["background"]).strip(), "options": values, "recommended": rec,
                               "required": True, "fill": "output"}
        if notes:
            fld["option_notes"] = notes
        if q.get("allow_other", True):
            fld["allow_other"] = True
        try:
            Field.from_dict(fld)
        except ValueError as e:
            raise CliError(f"--questions[{i}]: {e}")
        fields.append(fld)
    names = [f["name"] for f in fields]
    if len(set(names)) != len(names):
        raise CliError("--questions: ids must be unique")
    return fields


def ask_child(eng, tid: str, key: str, question: str, fields: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
    """The one ``human`` child item of a question card. Shared by the CLI and the run gateway."""
    taken = {it.key for it in items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).values()}
    title = item_headline(question, "question")
    child = {"key": _derive_key(f"{key} ask {title}", taken), "input_prompt": question, "role": HUMAN_ROLE,
             "next": "done"}
    if fields:
        child["output_form"] = {"fields": fields}
    else:
        child["template"] = "human"
    return child


def _ask_person(args, eng, tid: str, key: str, question: str, fields: Optional[List[Dict[str, Any]]] = None) -> None:
    """A yield of one ``human`` child: a question card; the answer resumes this item's session."""
    child = ask_child(eng, tid, key, question, fields)
    keys = eng.yield_items(tid, key, [child], roles=_roles(eng, tid), author=_author(args), agent_run=_agent_run())
    _wrote(args, eng, tid, _last_yield(eng, tid, key),
           [f"asked a person: {keys[0]}; end the run now: you resume in this session with their answer."], item=key)


def cmd_ask(args, eng):
    """Sugar for a yield of one ``human`` child (``_ask_person``)."""
    tid = _resolve_task(eng, args.task)
    key = args.item or _env_item(eng, tid, args.task)
    if not key:
        raise CliError("blast bb ask needs --item KEY (an item run has it in $BLAST_ITEM)")
    if in_comment_turn():
        raise CliError("blast bb ask is refused in a comment turn: it writes nothing to the board", code=3)
    question = (_text(" ".join(args.question)) if args.question else None) or ""
    if not question.strip():
        raise CliError("blast bb ask needs the question for a person")
    fields: List[Dict[str, Any]] = []
    for flag, compile_ in (("questions", questions_to_fields), ("todos", todo_fields),
                           ("output-fields", answer_fields)):
        raw = getattr(args, flag.replace("-", "_"), None)
        if raw is None:
            continue
        try:
            fields += compile_(json.loads(_text(raw) or ""))
        except json.JSONDecodeError as e:
            raise CliError(f"--{flag} is not valid JSON: {e}")
        except ValueError as e:
            raise CliError(f"--{flag}: {e}")
    if len({f["name"] for f in fields}) != len(fields):
        raise CliError("--questions, --todos and --output-fields: ids and names must be unique")
    _ask_person(args, eng, tid, key, question, fields or None)


def cmd_check(args, eng):
    """A person ticks (or fills) fields of a ``human`` item (``BlackboardMixin.check_human_item``)."""
    given, _, key = args.item_ref.partition("/")
    if not given or not key:
        raise CliError(f"bad item reference {args.item_ref!r}: use <task>/<item>")
    tid = _resolve_task(eng, given)
    item = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
    if item is None:
        raise CliError(f"task {tid} has no item {key!r} (blast bb show {tid} lists the task)")
    try:
        schema = {f.name: f for f in item_schema(item, eng.task_templates(tid)) or ()}
    except ItemRejected as e:
        raise CliError(str(e))
    patch: Dict[str, Any] = {}
    for pair in args.pairs:
        name, sep, value = pair.partition("=")
        kind = schema[name].type if name in schema else None
        if kind == "boolean":
            word = value.strip().lower() if sep else "true"
            if word not in ("true", "false"):
                raise CliError(f"{name} is a to-do: write {name}, {name}=true or {name}=false")
            patch[name] = word == "true"
            continue
        if not sep:
            if kind is not None:
                raise CliError(f"{name} is no to-do: write {name}=VALUE")
            value = "true"  # an unknown field: the engine refuses it
        if kind == "number" and value:
            try:
                patch[name] = float(value) if "." in value else int(value)
                continue
            except ValueError:
                pass
        patch[name] = value
    res = eng.check_human_item(tid, key, patch, roles=_roles(eng, tid), author=_author(args, "human"))
    if res["settled"]:
        _wrote_item(args, eng, tid, res["report_id"], lambda t: _item_hint(t, key))
        return
    t = eng.get_blackboard_state()["tasks"][tid]
    _emit(args, {"task": tid, "item": key, **res},
          [f"checked {tid}/{key} (still open)"] + _checklist_lines(t, items_of(t["entries"])[key]))


def cmd_todo(args, eng):
    """A person adds one to-do to the task's own checklist (``upsert_human_todos``)."""
    tid = _resolve_task(eng, args.task)
    text = (_text(args.text) or "").strip()
    if not text:
        raise CliError("blast bb todo needs the to-do's text")
    todo = {"text": text, **({"cmd": args.todo_cmd} if args.todo_cmd else {})}
    res = eng.upsert_human_todos(tid, "待办清单", [todo], roles=_roles(eng, tid), author=_author(args, "human"))
    t = eng.get_blackboard_state()["tasks"][tid]
    _emit(args, {"task": tid, **res},
          [f"added {res['fields'][0]} to {tid}/{res['key']}"] + _checklist_lines(t, items_of(t["entries"])[res["key"]]))


def _fill_from_artifacts(eng: BlastEngine, tid: str, key: str, form: Dict[str, Any]) -> None:
    """Fill the report's fields that declare ``fill_from`` (an artifact such as ``tests.json``, written by
    ``blast bb test run``) and the fields that ``summary_of`` them, when the caller left them out and the
    artifact is valid for the checkout now (its provider says so). Values given explicitly win; no
    artifact changes nothing."""
    try:
        from ..agents import testrun
        from ..harness.worktree import task_cwd
        providers = {"tests.json": testrun.fill_provider}  # coding semantics (git tree check) live with the provider
        item = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
        schema = report_schema(item, eng.task_templates(tid)) if item is not None else None
        sources = [f for f in schema or () if f.fill_from]
        roots = list(eng.project.roots) if eng.project is not None else []
        if not sources or not roots:
            return
        cwd = task_cwd(roots[0], tid, eng.get_blackboard_state()["tasks"][tid])
        filled = {}
        for f in sources:
            provider = providers.get(f.fill_from)
            rel = f"refs/{tid}/{key.replace('/', '_')}.{f.fill_from}"
            path = eng.resolve_ref_path(rel)
            res = provider(path, cwd) if provider and path.exists() else None
            if res:
                filled[f.name] = (rel, res)
        stats = {f.name: f.summary_of for f in schema or () if f.summary_of in filled and f.name not in form}
    except Exception:
        return
    for name, (rel, res) in filled.items():
        form.setdefault(name, f"{res['cmd']}: {res['line']}\n{name}: {rel}")
    for name, src in stats.items():
        form[name] = filled[src][1]["line"]


def cmd_report(args, eng):
    """End a work item: a REPORT (its success criterion was met), or with --blocked a BLOCKED
    (it cannot be met). A director's REPORT may add items, retry or drop blocked ones, or close
    the task; the engine validates it and writes it in one append, or writes nothing.
    The form is the ``--form -`` document, then ``--form-json``, then ``--field``; later ones win."""
    _refuse_attach(args, "report")
    tid = _resolve_task(eng, args.task)
    key = args.item or _env_item(eng, tid, args.task)
    if in_comment_turn():
        raise CliError("blast bb report is refused in a comment turn ($BLAST_TURN=comment): it answers in its "
                       "final message and writes nothing to the board; only a person resolves the thread", code=3)
    if args.decline and os.environ.get("BLAST_ITEM"):
        raise CliError(f"blast bb report --decline is for people: an item run ($BLAST_ITEM={os.environ['BLAST_ITEM']}) "
                       f"may not decline a question", code=3)
    if args.decline and args.blocked is not None:
        raise CliError("--decline and --blocked do not go together")
    if not key:
        raise CliError("blast bb report ends a work item: pass --item KEY (an item run has it in $BLAST_ITEM)")
    if os.environ.get("BLAST_ITEM") == key:  # an agent's run: a question's comment turn only talks
        it = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
        if it is not None and it.role == HUMAN_ROLE:
            raise CliError(f"item {key!r} is a question for a person: a comment turn answers in its final "
                           f"message and writes nothing to the board; only a person resolves it", code=3)
    retry = _split_ids(args.retry)
    if args.pin and len(retry) != 1:
        raise CliError("--pin requires exactly one --retry target")
    directing = [f for f, v in (("--flow", args.flow is not None), ("--items", args.items is not None),
                                ("--drop", args.drop), ("--retry", args.retry),
                                ("--defer", args.defer),
                                ("--close", args.close), ("--answer", args.answer),
                                ("--unfreeze", args.unfreeze)) if v]
    learns = args.learning
    if args.blocked is not None:
        others = directing + [f for f, v in (("--summary", args.summary),
                                             ("--form", args.form), ("--learning", learns), ("--verified", args.verified)) if v]
        if others:
            raise CliError(f"--blocked takes only the reason and --point, not {', '.join(others)}")
        reason = _text(args.blocked) or ""
        if not reason.strip():
            raise CliError("--blocked needs a reason: why the item's success criterion cannot be met")
        eid = eng.block_item(tid, key, _summary(reason, args.point, what="--blocked"), author=_author(args),
                             agent_run=_agent_run())
        _wrote(args, eng, tid, eid, item=key, show_next=False)
        return
    given = _form_arg(args)
    doc = _report_doc(args, eng, tid, key)
    doc_summary = doc.pop("summary", None)
    form = {**doc, **given}
    text = _text(args.summary) if args.summary is not None else doc_summary
    if args.decline and not (text or "").strip():
        text = "Declined"
    if not (text or "").strip():
        raise CliError("blast bb report needs --summary TITLE or a <summary> section of --form - (or --blocked REASON when the item cannot be met)")
    summary = _summary(text, args.point)
    if learns and not args.close:
        raise CliError("--learning goes with --close")
    cur = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
    roles = _roles(eng, tid)
    flow = None
    if args.flow is not None:
        if args.items is not None or args.close:
            raise CliError("--flow cannot be combined with --items or --close")
        flow = _json_source(args.flow, "--flow")
        if not isinstance(flow, dict):
            raise CliError("--flow requires a JSON object")
    items = _items_arg(args.items) if args.items is not None else None
    if items:
        _check_available(items, roles, eng, tid)
    _warn_duplicate(eng, tid, summary)
    close_learnings = _learnings(args) if args.close else []
    if close_learnings:
        _learning_source(close_learnings, tid, key or os.environ.get("BLAST_ITEM"))
    close = {"outcome": args.close, "learnings": close_learnings or None} if args.close else None
    _parse_booleans(args, form, _report_fields(eng, tid, key))
    claimed = dict(form)
    _fill_from_artifacts(eng, tid, key, form)
    cited = _refs(eng, args.ref)
    if not args.decline and (cur is None or cur.role != HUMAN_ROLE):
        conflict, warnings = evidence.check(eng, summary, claimed, form, cited or ())
        for warning in warnings:
            print(f"warning: {warning}", file=sys.stderr)
        if conflict:
            raise CliError(conflict, code=3)
    eid = eng.report_item(tid, key, summary, roles=roles, items=items, flow=flow, drop=_split_ids(args.drop),
                          retry=retry, pins=args.pin or [], deferred=args.defer or [], verified=args.verified or [],
                          close=close, refs=cited,
                          author=_author(args, "human") if cur is not None and cur.role == HUMAN_ROLE
                          else _author(args), form=form or None, next_=_next_arg(args.next),
                          agent_run=_agent_run(), retest=_split_ids(args.retest), answer=_split_ids(args.answer),
                          unfreeze=_split_ids(args.unfreeze),
                          declined=args.decline)
    extra = _report_effects(eng, tid, eid) if directing else []
    if cur is not None and cur.role == HUMAN_ROLE:  # a person closes it: what happens next, not an agent's stop
        _wrote_item(args, eng, tid, eid, lambda t: _item_hint(t, key), extra)
        return
    _wrote(args, eng, tid, eid, extra, item=key, show_next=False)
