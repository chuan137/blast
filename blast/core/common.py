"""Common I/O, locking and ID generation utilities shared across subsystems."""
import fcntl
import hashlib
import html
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import IO, Any, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence

log = logging.getLogger(__name__)


def write_locked(f: IO[str], entry: Dict[str, Any]) -> None:
    """Append one JSONL record while repairing any missing trailing newline left
    by a prior process crash mid-line (M4), so the new record is never concatenated
    onto a torn line."""
    write_locked_many(f, [entry])


# An atomic batch (docs/design/declarative-flows.md §3.1): each of its records carries ``batch_id`` and
# ``batch_seq`` (0, 1, ...), and a last line BATCH_COMMIT {"batch_id", "count"} commits them. A batch
# without its marker is invisible to every reader and is cut off before the next append.
BATCH_ID = "batch_id"
BATCH_SEQ = "batch_seq"
BATCH_COMMIT = "BATCH_COMMIT"


class BoardCorrupt(ValueError):
    """A batch is damaged somewhere other than the uncommitted end of the file."""


def batch_lines(batch_id: str, entries: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """``entries`` as the lines of one atomic batch, commit marker last."""
    return ([{**e, BATCH_ID: batch_id, BATCH_SEQ: n} for n, e in enumerate(entries)]
            + [{"action": BATCH_COMMIT, BATCH_ID: batch_id, "count": len(entries)}])


def _parsed(line: bytes) -> Any:
    try:
        return json.loads(line.decode("utf-8", errors="replace"))
    except ValueError:
        return None


def _drop_uncommitted_batch(fd: int) -> None:
    """Truncate a batch a crash left without its commit marker (the caller holds LOCK_EX)."""
    size = os.fstat(fd).st_size
    window = 1 << 16
    while size:
        start = max(0, size - window)
        lines = os.pread(fd, size - start, start).splitlines(keepends=True)
        if start:
            lines = lines[1:]  # it may begin mid-line
        offset = size
        batch = None
        for line in reversed(lines):
            rec = _parsed(line)
            if rec is None and batch is None:  # a torn or blank last line
                offset -= len(line)
                continue
            if batch is None:
                if not isinstance(rec, dict) or BATCH_ID not in rec or rec.get("action") == BATCH_COMMIT:
                    return
                batch = rec[BATCH_ID]
            if not isinstance(rec, dict) or rec.get(BATCH_ID) != batch:
                return  # not the start of this batch: damaged, left for the reader to report
            offset -= len(line)
            if rec.get(BATCH_SEQ) == 0:
                os.ftruncate(fd, offset)
                return
        if not start:
            return
        window *= 2


def write_locked_many(f: IO[str], entries: List[Dict[str, Any]]) -> None:
    """Append several JSONL records as one write and one flush, so a crash cannot
    leave only some of them on disk (short of a torn final line, which replay skips)."""
    fd = f.fileno()
    _drop_uncommitted_batch(fd)
    size = os.fstat(fd).st_size
    f.seek(0, os.SEEK_END)
    prefix = "\n" if size > 0 and os.pread(fd, 1, size - 1) != b"\n" else ""
    f.write(prefix + "".join(json.dumps(e) + "\n" for e in entries))
    f.flush()


def append_record(path: Path, entry: Dict[str, Any]) -> None:
    """Atomically append a record to a JSONL file under LOCK_EX."""
    with open(path, "a+", encoding="utf-8", errors="replace") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            write_locked(f, entry)
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def iter_records(f: IO[str], path: Path) -> Iterator[Dict[str, Any]]:
    """Parse JSONL from an open file, skipping (and logging) malformed lines,
    e.g. a line truncated by a crash mid-write."""
    for lineno, line in enumerate(f, 1):
        if not line.strip():
            continue
        try:
            yield json.loads(line)
        except json.JSONDecodeError:
            log.warning("skipping malformed line %d in %s", lineno, path)


def new_memory_id(existing: Optional[Dict[str, Any]] = None) -> str:
    """Generate a 48-bit random memory ID (collision p ~ 1.8e-7 at 10k events)."""
    while True:
        eid = f"e_{uuid.uuid4().hex[:12]}"
        if existing is None or eid not in existing:
            return eid


# Board records and ids.
#
# a task's board.jsonl holds two kinds of record (docs/design/board-messages-events.md):
#
# - messages (kind "msg"): what agents and people say or decide. Message k of task tN is tN.k
#   (t3.1, t3.2, ... with no gaps).
# - events (kind "event"): runtime bookkeeping and task metadata. Event k of task tN is tN#k.
#
# Both series are per task and independent. A task id is t<n> (the number is the id), claimed by
# creating tasks/t<n>/; a task's records live in tasks/t<n>/board.jsonl.
TASK_PREFIX = "t"
MSG = "msg"
EVENT = "event"
KINDS = (MSG, EVENT)
ID_SEP = {MSG: ".", EVENT: "#"}
ENTRY_SEP = ID_SEP[MSG]
EVENT_SEP = ID_SEP[EVENT]

TASK_CREATED = "TASK_CREATED"
TASK_UPDATED = "TASK_UPDATED"
AGENT_STARTED = "AGENT_STARTED"
AGENT_FINISHED = "AGENT_FINISHED"
ITEM_UPDATED = "ITEM_UPDATED"  # where a work item is now: a patch of its stored state (core/items.py, fold)
EVENT_ACTIONS = frozenset({TASK_CREATED, TASK_UPDATED, AGENT_STARTED, AGENT_FINISHED, ITEM_UPDATED,
                           "CLAIM_RENEWED", "POLICY_REQUEST", "POLICY_DECISION", "POLICY_USED"})
MESSAGE_ACTIONS = frozenset({
    "CHECKPOINT", "REPORT", "STALE_REPORT", "YIELD", "DELEGATE", "BLOCKED", "HUMAN_REPLY", "RESOLVE_TASK",
    "ITEM", "DROP", "RETRY", "WAKE", "PROGRESS", "FLOW", "FLOW_LOOP",
})
ACTIONS_BY_KIND = {MSG: MESSAGE_ACTIONS, EVENT: EVENT_ACTIONS}
# Required fields per kind, beyond what new_record always sets (id, task, kind, action, timestamp).
REQUIRED_FIELDS = {MSG: ("author",), EVENT: ()}
# Per-action required fields of messages beyond ``author`` (and ``summary``, SUMMARY_ACTIONS). A legacy WAKE is the
# harness waking a task's director item (docs/design/interactive-planner.md §3.2): ``item``, ``why`` and an
# optional ``final``.
# FLOW is a compiled declarative flow (immutable); FLOW_LOOP one transition of one of its review gates.
MESSAGE_FIELDS = {"WAKE": ("item", "why"),
                  "FLOW": ("flow_id", "version", "spec", "root_keys"),
                  "FLOW_LOOP": ("flow_id", "gate_key")}
# The messages that say something carry a structured ``summary`` {"title", "points"} (work-item-forms.md §4).
# An ITEM declares input_prompt and has no summary.
SUMMARY_ACTIONS = frozenset({"STALE_REPORT", "REPORT", "RESOLVE_TASK", "BLOCKED", "HUMAN_REPLY", "DROP", "CHECKPOINT", "YIELD", "DELEGATE",
                             "RETRY", "WAKE", "PROGRESS"})
SUMMARY_TITLE_MAX_CHARS = 160
SUMMARY_POINT_MAX_CHARS = 300
SUMMARY_MAX_CHARS = 1500  # title and points together
REPORT_SUMMARY_MAX_CHARS = 300  # the same total for an agent item's REPORT
TITLE_MAX_CHARS = 120  # task title or item headline
INPUT_PROMPT_MAX_CHARS = 4000
GOAL_MAX_CHARS = 1500  # a task's or an item's goal in all
GOAL_PARAGRAPH_MAX_CHARS = 400  # one prose paragraph or list item in a goal
CONSTRAINT_MAX_CHARS = 240  # one constraint (single line)
CONSTRAINTS_MAX_CHARS = 1500  # all constraints of a task or item together
# Per-action required fields of events, checked on write.
EVENT_FIELDS = {
    "CLAIM_RENEWED": ("started", "expires_at"),
    "POLICY_REQUEST": ("started", "item", "operation", "resource", "digest", "reason"),
    "POLICY_DECISION": ("started", "item", "request", "decision", "author"),
    "POLICY_USED": ("started", "item", "request"),
    TASK_CREATED: ("title", "author"),
    TASK_UPDATED: ("changes",),
    AGENT_STARTED: ("role",),
    AGENT_FINISHED: ("started", "outcome"),
    ITEM_UPDATED: ("item", "changes", "author"),  # optional ``cause``: the record that caused the change
}
# Optional fields of TASK_CREATED with their defaults (docs/design/work-items.md): ``approve`` says
# which director items wait for a person. There is no task kind; a task with a ``flow`` runs that
# registered flow, and ``flow`` is absent on other tasks.
TASK_CREATED_OPTIONAL = {TASK_CREATED: {"approve": "none", "flow": None, "worktree": False}}
TASK_APPROVE_MODES = ("none", "writes", "all")
# Task metadata a TASK_UPDATED event may change ({field: new value}).
# ``max_attempts`` (runs per item before giving up; replaces every item's own limit) and ``models``
# ({role: model} a role runs on unless its item names one) are the task's run settings.
TASK_FIELDS = ("title", "goal", "constraints", "tags", "max_cost_usd",
               "max_attempts", "models", "merge", "links", "run", "director")
# The settings fields among them are copies of what the task's settings.json got: the file is the truth and
# replay does not fold them (board-messages-events.md, Task state and settings).
SETTINGS_COPIES = ("max_cost_usd", "max_attempts", "models", "run", "director")
# ``links``: [{"type": one of LINK_TYPES, "task": id}] from this task to another. Only ``blocks`` holds a
# task back (the target does not start until this task is RESOLVED); part-of and relates are display only.
LINK_TYPES = ("blocks", "part-of", "relates")
# ``merge``: where the task's branch went, {"commit", "from" (the base before the merge), "base", "branch"}; recorded once (blast.harness.gitstate)

_NUMBERED_TASK_RE = re.compile(rf"^{TASK_PREFIX}(\d+)$")
_NUMBER_QUERY_RE = re.compile(rf"^(?:#|{TASK_PREFIX})?(\d+)$")
# A task id is t<n> and nothing else (projects.md §4.2): the number is the id.
TASK_ID_RE = re.compile(r"^t[1-9][0-9]*$")


# Structured summaries (work-item-forms.md §4): ``{"title": one line, "points": [str, ...]}``.
_BULLET_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")


def split_summary(text: Any, points: Optional[Iterable[Any]] = None) -> Dict[str, Any]:
    """A summary from text: its first non-empty line is the ``title``, every later non-empty line a
    point (a leading list marker dropped), then ``points`` (the CLI's ``--point``s). Not validated."""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln.strip()]
    title = lines[0].lstrip("#").strip() if lines else ""
    pts = [_BULLET_RE.sub("", ln).strip() for ln in lines[1:]]
    pts += [str(p).strip() for p in points or () if str(p).strip()]
    return {"title": title, "points": [p for p in pts if p]}


def validate_summary(summary: Any, max_total: int = SUMMARY_MAX_CHARS) -> Dict[str, Any]:
    """``summary`` checked and copied: a ``{"title", "points"}`` object with a one-line title of at most
    SUMMARY_TITLE_MAX_CHARS, points of at most SUMMARY_POINT_MAX_CHARS each and ``max_total``
    in all. ValueError otherwise."""
    if not isinstance(summary, Mapping):
        raise ValueError('summary must be an object {"title": str, "points": [str, ...]}')
    extra = sorted(set(summary) - {"title", "points"})
    if extra:
        raise ValueError(f"summary has unknown fields {', '.join(extra)} (fields: title, points)")
    title = summary.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError("summary needs a title: one line that says what was done or decided")
    title = title.strip()
    if "\n" in title:
        raise ValueError("the summary title is one line; put the rest in points (--point)")
    if len(title) > SUMMARY_TITLE_MAX_CHARS:
        raise ValueError(f"the summary title is {len(title)} chars (max {SUMMARY_TITLE_MAX_CHARS}); "
                         f"keep the headline short and put the details in points (--point)")
    points = summary.get("points") or []
    if not isinstance(points, (list, tuple)) or not all(isinstance(p, str) for p in points):
        raise ValueError("summary points must be a list of strings")
    points = [p.strip() for p in points if p.strip()]
    long = [i + 1 for i, p in enumerate(points) if len(p) > SUMMARY_POINT_MAX_CHARS]
    if long:
        raise ValueError(f"summary point {long[0]} is over {SUMMARY_POINT_MAX_CHARS} chars; "
                         f"split it, or put the details in a form field")
    total = len(title) + sum(len(p) for p in points)
    if total > max_total:
        raise ValueError(f"summary is {total} chars (max {max_total}); "
                         f"keep the gist here and put the details in a form field")
    return {"title": title, "points": points}


def _chunks(text: str, limit: int) -> List[str]:
    """``text`` in pieces of at most ``limit`` chars, cut after a sentence where one is near, else at a word."""
    out: List[str] = []
    while len(text) > limit:
        head = text[:limit]
        m = max((m.end() for m in re.finditer(r"[.!?;:](?=\s)", head)), default=0)
        cut = m if m >= limit // 3 else (head.rfind(" ") if head.rfind(" ") > 0 else limit)
        out.append(text[:cut].strip())
        text = text[cut:].strip()
    return out + ([text] if text else [])


def summary_of(text: Any) -> Dict[str, Any]:
    """A summary the code writes from text it was given (a reason, an agent's comment): ``split_summary``,
    with a first line too long for a title cut at its first sentence (else at a word, the whole line then
    kept as points), and every point over SUMMARY_POINT_MAX_CHARS split into several."""
    s = split_summary(text)
    title, points = s["title"], s["points"]
    if len(title) > SUMMARY_TITLE_MAX_CHARS:
        m = re.search(r"[.!?;:](?=\s)", title[:SUMMARY_TITLE_MAX_CHARS])
        if m and m.start() >= 16:
            title, rest = title[:m.start() + 1].strip(), title[m.start() + 1:].strip()
            points = ([rest] if rest else []) + points
        else:
            points = [title] + points
            title = title[:SUMMARY_TITLE_MAX_CHARS - 1].rsplit(" ", 1)[0] + "…"
    return {"title": title, "points": [c for p in points for c in _chunks(p, SUMMARY_POINT_MAX_CHARS)]}


_BRACKETS = {"(": ")", "[": "]", "<": ">"}
_CLOSERS = {v: k for k, v in _BRACKETS.items()}


def _first_unclosed(text: str) -> int:
    """Index of the earliest opener in ``text`` that no later closer matches, -1 when all close."""
    stack: List[int] = []
    for i, ch in enumerate(text):
        if ch in _BRACKETS:
            stack.append(i)
        elif ch in _CLOSERS and stack and text[stack[-1]] == _CLOSERS[ch]:
            stack.pop()
    return stack[0] if stack else -1


def _last_unopened(text: str) -> int:
    """Index of the latest closer in ``text`` that no earlier opener matches, -1 when none."""
    stack: List[str] = []
    last = -1
    for i, ch in enumerate(text):
        if ch in _BRACKETS:
            stack.append(ch)
        elif ch in _CLOSERS:
            if stack and stack[-1] == _CLOSERS[ch]:
                stack.pop()
            else:
                last = i
    return last


def balanced(text: str) -> bool:
    """Every ``()``, ``[]`` and ``<>`` in ``text`` opens and closes in order."""
    stack: List[str] = []
    for ch in text:
        if ch in _BRACKETS:
            stack.append(ch)
        elif ch in _CLOSERS:
            if not stack or stack[-1] != _CLOSERS[ch]:
                return False
            stack.pop()
    return not stack


def _strip_brackets(text: str) -> str:
    """``text`` with every bracket char dropped: the last resort for a title that stays unbalanced."""
    return re.sub(r"\s+", " ", re.sub(r"[()\[\]<>]", "", text)).strip()


def error_title(line: Any, limit: int = SUMMARY_TITLE_MAX_CHARS) -> str:
    """A one-line title from an error line (docs/design/blocked-item-report.md §1.2): its first sentence
    (a ``[.!?]`` then a space and a capital; a colon never cuts), whole when it fits ``limit``, else a head
    (~60%, keeps the status) and a tail (~40%, keeps the cause) cut at words and joined by `` … ``. An
    opener left unclosed in the head, or a closer left unopened in the tail, is cut away; the result
    always has balanced ``()``, ``[]`` and ``<>``."""
    text = " ".join(str(line or "").split())
    m = re.search(r"[.!?](?=\s+[A-Z])", text)
    if m:
        text = text[:m.start() + 1]
    text = text.rstrip(".").strip()
    if len(text) <= limit:
        return text if balanced(text) else _strip_brackets(text)[:limit]
    sep = " … "
    room = limit - len(sep)
    head_n = room * 6 // 10
    tail_n = room - head_n
    head = text[:head_n]
    if " " in head and not text[head_n:head_n + 1].isspace():
        head = head.rsplit(" ", 1)[0]
    tail = text[-tail_n:]
    if " " in tail and not text[-tail_n - 1:-tail_n].isspace():
        tail = tail.split(" ", 1)[1]
    cut = _first_unclosed(head)
    if cut >= 0:
        head = head[:cut]
    cut = _last_unopened(tail)
    if cut >= 0:
        tail = tail[cut + 1:]
    head, tail = head.strip(" ,;:-"), tail.strip(" ,;:-")
    out = sep.join(p for p in (head, tail) if p) or text[:limit]
    return out if balanced(out) and len(out) <= limit else _strip_brackets(out)[:limit]


def summary_title(summary: Any) -> str:
    """A summary's title ('' for none)."""
    return str(summary.get("title") or "") if isinstance(summary, Mapping) else ""


def summary_points(summary: Any) -> List[str]:
    return [str(p) for p in summary.get("points") or []] if isinstance(summary, Mapping) else []


def summary_text(summary: Any, bullet: str = "- ") -> str:
    """A summary as Markdown: the title, then one bulleted line per point ('' for none). A point that is a
    quote line (``> ...``, a reply quoting a file) stays one, so the quote reads back as written."""
    title = summary_title(summary)
    return "\n".join([title] + [p if p.startswith(">") else bullet + p for p in summary_points(summary)]) if title else ""


# Typed refs (projects.md §4.8): ``{"type": one of REF_TYPES, "value": str, "relation"?: str}``.
REF_TYPES = ("file", "task", "record", "memory", "pr", "commit", "url")
_REF_PREFIX_RE = re.compile(r"^([a-z][a-z0-9_-]*):(?!//)(.+)$")
_TASK_REF_RE = re.compile(r"^(?:[A-Za-z0-9][\w-]*:)?t[1-9][0-9]*$")
_RECORD_REF_RE = re.compile(r"^(?:[A-Za-z0-9][\w-]*:)?(?:t[1-9][0-9]*[.#][0-9]+|r[1-9][0-9]*\.[1-9][0-9]*)$")
_MEMORY_REF_RE = re.compile(r"^e_[0-9a-f]+$")
_PR_REF_RE = re.compile(r"^#[0-9]+$")
_RELATION_RE = re.compile(r"^[a-z][a-z0-9_-]*$")


def _bare_ref(value: str) -> Dict[str, str]:
    if value.startswith(("http://", "https://")):
        return {"type": "url", "value": value}
    if _MEMORY_REF_RE.match(value):
        return {"type": "memory", "value": value}
    if _RECORD_REF_RE.match(value):
        return {"type": "record", "value": value}
    if _TASK_REF_RE.match(value):
        return {"type": "task", "value": value}
    if _PR_REF_RE.match(value):
        return {"type": "pr", "value": value}
    return {"type": "file", "value": value}


def parse_ref(text: Any, projects: Iterable[str] = ()) -> Dict[str, str]:
    """A typed ref from the CLI's shorthand: ``t12`` a task, ``t12.3`` / ``t12#3`` / ``r1.2`` a record (either with
    a ``<project>:`` prefix, ``projects`` naming the project ids), ``e_...`` a memory, ``https://...`` a url,
    ``#128`` a pr, anything else a file. An explicit ``<type>:`` prefix (``pr:128``, ``commit:c053ee5``)
    sets the type; any other ``<relation>:`` prefix (``follow-up:t46``, ``spec:docs/x.md``) sets the
    relation. ValueError for an empty ref."""
    s = str(text or "").strip()
    if not s:
        raise ValueError("a ref must not be empty")
    relation: Optional[str] = None
    projects = set(projects)
    m = _REF_PREFIX_RE.match(s)
    if m and m.group(1) not in REF_TYPES and m.group(1) not in projects:
        relation, s = m.group(1), m.group(2).strip()
        m = _REF_PREFIX_RE.match(s)
    if m and m.group(1) in REF_TYPES:
        kind, value = m.group(1), m.group(2).strip()
        if kind == "pr" and value.isdigit():
            value = "#" + value
        ref = {"type": kind, "value": value}
    else:
        ref = _bare_ref(s)
    if relation:
        ref["relation"] = relation
    return ref


def validate_refs(refs: Any) -> List[Dict[str, str]]:
    """``refs`` checked and copied: a list of ``{"type", "value", "relation"?}`` with ``type`` one of
    REF_TYPES, without repeats (same type and value). ValueError otherwise."""
    if refs is None:
        return []
    if not isinstance(refs, (list, tuple)):
        raise ValueError("refs must be a list of {type, value, relation?} objects")
    out: List[Dict[str, str]] = []
    for r in refs:
        if not isinstance(r, Mapping):
            raise ValueError(f"ref {r!r} must be an object {{type, value, relation?}}; "
                             f"the CLI's --ref parses shorthand (parse_ref)")
        extra = sorted(set(r) - {"type", "value", "relation"})
        if extra:
            raise ValueError(f"ref has unknown fields {', '.join(extra)} (fields: type, value, relation)")
        if r.get("type") not in REF_TYPES:
            raise ValueError(f"ref type must be one of {', '.join(REF_TYPES)}, got {r.get('type')!r}")
        value = r.get("value")
        if not isinstance(value, str) or not value.strip():
            raise ValueError("a ref needs a value")
        ref = {"type": r["type"], "value": value.strip()}
        rel = r.get("relation")
        if rel is not None:
            if not isinstance(rel, str) or not _RELATION_RE.match(rel):
                raise ValueError(f"ref relation must be a lowercase word (e.g. spec, follow-up), got {rel!r}")
            ref["relation"] = rel
        same = next((o for o in out if o["type"] == ref["type"] and o["value"] == ref["value"]), None)
        if same is None:
            out.append(ref)
        elif "relation" in ref and "relation" not in same:  # the same ref again, now saying how it relates
            same["relation"] = ref["relation"]
    return out


def file_ref(value: str, relation: Optional[str] = None) -> Dict[str, str]:
    return {"type": "file", "value": value, **({"relation": relation} if relation else {})}


def merge_refs(*groups: Iterable[Mapping[str, str]]) -> List[Dict[str, str]]:
    """The refs of every group in order, without repeats (same type and value)."""
    return validate_refs([r for g in groups for r in g or ()])


def ref_values(refs: Any, *types: str) -> List[str]:
    """The values of ``refs`` (of the given ``types``, or all)."""
    return [str(r.get("value")) for r in refs or () if isinstance(r, Mapping) and (not types or r.get("type") in types)]


def validate_input_prompt(prompt: Any) -> str:
    if not isinstance(prompt, str) or not prompt.strip():
        raise ValueError("input_prompt is required and must be non-empty text")
    if len(prompt) > INPUT_PROMPT_MAX_CHARS:
        raise ValueError(f"input_prompt is {len(prompt)} chars (max {INPUT_PROMPT_MAX_CHARS})")
    return prompt


def item_headline(prompt: str, fallback: str) -> str:
    line = next((s.strip() for s in prompt.splitlines() if s.strip()), "")
    line = re.sub(r"^(?:(?:#{1,6}|[-*+•]|\d+[.)])(?:\s+|$))+", "", line)
    return line[:TITLE_MAX_CHARS].rstrip() or fallback


def legacy_item_prompt(title: str, goal: str, constraints: Sequence[str]) -> str:
    bullets = "\n".join(f"- {c}" for c in constraints)
    return "\n\n".join(s for s in (title, goal, bullets) if s)


def validate_title(title: Any, what: str = "title") -> str:
    """A task's or an item's title: one non-empty line of at most TITLE_MAX_CHARS."""
    if not isinstance(title, str) or not title.strip():
        raise ValueError(f"{what} is required: one short line")
    t = title.strip()
    if "\n" in t:
        raise ValueError(f"{what} is one line; put the rest in the goal (--goal) or constraints (--constraint)")
    if len(t) > TITLE_MAX_CHARS:
        raise ValueError(f"{what} is {len(t)} chars (max {TITLE_MAX_CHARS}); keep it short and put the rest in the goal")
    return t


_GOAL_FENCE_RE = re.compile(r"^\s*```")
_GOAL_LIST_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s+")
_GOAL_STANDALONE_RE = re.compile(r"^\s*(?:#{1,6}\s+|>\s?|---\s*$|\*\*\*\s*$|\|.*\|\s*$)")


def validate_goal(goal: Any) -> str:
    """A task's or an item's goal: optional text of at most GOAL_MAX_CHARS, with no prose
    paragraph or list item over GOAL_PARAGRAPH_MAX_CHARS (fenced code blocks are exempt from the
    paragraph cap, though they still count toward GOAL_MAX_CHARS)."""
    if goal is None:
        return ""
    if not isinstance(goal, str):
        raise ValueError("goal must be text")
    t = goal.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not t:
        return ""
    if len(t) > GOAL_MAX_CHARS:
        raise ValueError(
            f"goal is {len(t)} chars (max {GOAL_MAX_CHARS}); "
            f"keep the brief concise and put long specs in a file cited with --ref"
        )
    in_code = False
    para: List[str] = []

    def flush() -> None:
        if not para:
            return
        joined = " ".join(para)
        para.clear()
        if len(joined) > GOAL_PARAGRAPH_MAX_CHARS:
            raise ValueError(
                f"goal has a {len(joined)}-char paragraph (max {GOAL_PARAGRAPH_MAX_CHARS}); "
                f"break it into short paragraphs or '-' bullets, or move details to a file cited with --ref"
            )

    for raw in t.split("\n"):
        if _GOAL_FENCE_RE.match(raw):
            flush()
            in_code = not in_code
            continue
        if in_code:
            continue
        line = raw.strip()
        if not line:
            flush()
            continue
        if _GOAL_STANDALONE_RE.match(raw):
            flush()
            if len(line) > GOAL_PARAGRAPH_MAX_CHARS:
                raise ValueError(
                    f"goal has a {len(line)}-char line (max {GOAL_PARAGRAPH_MAX_CHARS}); "
                    f"break it into shorter bullets or paragraphs, or move details to a file cited with --ref"
                )
            continue
        if _GOAL_LIST_RE.match(raw):
            flush()
            para.append(line)
            continue
        para.append(line)
    flush()
    return t


def validate_constraints(constraints: Any) -> List[str]:
    """Acceptance criteria / constraints on a task or item: list of non-empty single-line strings,
    each at most CONSTRAINT_MAX_CHARS and at most CONSTRAINTS_MAX_CHARS in all."""
    if constraints is None:
        return []
    if isinstance(constraints, str) or not isinstance(constraints, (list, tuple)) or not all(
            isinstance(c, str) for c in constraints):
        raise ValueError("constraints must be a list of strings")
    out: List[str] = []
    for c in constraints:
        s = c.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not s:
            continue
        idx = len(out) + 1
        if "\n" in s:
            raise ValueError(f"constraint {idx} must be one line; pass each criterion as its own --constraint")
        if len(s) > CONSTRAINT_MAX_CHARS:
            raise ValueError(
                f"constraint {idx} is {len(s)} chars (max {CONSTRAINT_MAX_CHARS}); "
                f"split it into separate --constraint entries or put detail in a --ref file"
            )
        out.append(s)
    total = sum(len(c) for c in out)
    if total > CONSTRAINTS_MAX_CHARS:
        raise ValueError(
            f"constraints total {total} chars (max {CONSTRAINTS_MAX_CHARS}); "
            f"keep criteria concise and put detailed specs in a --ref file"
        )
    return out


def is_message(rec: Dict[str, Any]) -> bool:
    return rec.get("kind") == MSG


def is_event(rec: Dict[str, Any]) -> bool:
    return rec.get("kind") == EVENT


def kind_of(action: str) -> str:
    """The kind an action is written as: MSG or EVENT. ValueError for an unknown action."""
    for kind, actions in ACTIONS_BY_KIND.items():
        if action in actions:
            return kind
    raise ValueError(f"unknown board action {action!r}")


class UnknownTaskError(KeyError):
    """No task matches; a KeyError whose message prints without KeyError's quotes."""

    def __str__(self) -> str:
        return str(self.args[0]) if self.args else ""


def task_number(task: str) -> Optional[int]:
    """12 for t12; None for anything else (a task id is t<n> only)."""
    m = _NUMBERED_TASK_RE.match(task or "")
    return int(m.group(1)) if m else None


def task_label(task: str) -> str:
    """How a task is shown: its id, t<n>."""
    return task


def claim_task_dir(tasks_dir: Path, task: str) -> Path:
    """Claim ``task`` by creating ``tasks_dir/<task>``: mkdir is atomic, so of two claimants of
    the same number exactly one wins. FileExistsError for the other."""
    validate_task_id(task)
    Path(tasks_dir).mkdir(parents=True, exist_ok=True)
    d = Path(tasks_dir) / task
    d.mkdir()
    return d


def task_numbers_in_use(tasks_dir: Path) -> List[int]:
    try:
        return [n for p in Path(tasks_dir).iterdir() if p.is_dir() and (n := task_number(p.name)) is not None]
    except OSError:
        return []


def new_task_id(tasks_dir: Path) -> str:
    """Claim the next task number: ``mkdir tasks/t<max+1>``, retried while another declare takes
    that number first. Returns the id; its directory exists on return."""
    while True:
        task = f"{TASK_PREFIX}{max(task_numbers_in_use(tasks_dir), default=0) + 1}"
        try:
            claim_task_dir(tasks_dir, task)
            return task
        except FileExistsError:
            continue


def match_task(query: str, tasks: Dict[str, Dict[str, Any]]) -> str:
    """Resolve what a person typed to a task id. ``tasks`` maps id -> {"title", "number"}.

    1. an exact id (t12);
    2. a number: t12, 12 or #12 (the task numbered 12);
    3. else words of the title, case-insensitive: one match wins, several raise
       LookupError listing every match as `tN 'title'`.
    UnknownTaskError (a KeyError) when nothing matches."""
    q = (query or "").strip()
    if q in tasks:
        return q
    m = _NUMBER_QUERY_RE.match(q)
    if m:
        n = int(m.group(1))
        for tid, t in tasks.items():
            if t.get("number") == n:
                return tid
        raise UnknownTaskError(f"unknown task {query!r}: no task is numbered {n}")
    words = q.lower().split()
    hits = [tid for tid, t in tasks.items()
            if words and all(w in str(t.get("title") or "").lower() for w in words)]
    if len(hits) == 1:
        return hits[0]
    if hits:
        listing = "; ".join(f"{task_label(tid)} {str(tasks[tid].get('title') or '')!r}"
                            for tid in hits)
        raise LookupError(f"{len(hits)} tasks match {query!r}: {listing}")
    raise UnknownTaskError(f"unknown task {query!r}")


def record_seq(label: str, rid: Any, kind: str) -> Optional[int]:
    """The sequence number of record id ``rid`` of kind ``kind`` in the task shown as
    ``label`` (3 for t12.3 as a message, 3 for t12#3 as an event), else None."""
    if not isinstance(rid, str):
        return None
    head, sep, tail = rid.rpartition(ID_SEP[kind])
    return int(tail) if sep and head == label and tail.isdigit() else None


def next_record_id(label: str, records: Iterable[Dict[str, Any]], kind: str) -> str:
    """The id of the next ``kind`` record of the task shown as ``label`` (tN), given the
    task's records so far: tN.<k> for a message, tN#<k> for an event, k counting from 1."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    taken = [s for r in records if r.get("kind") == kind
             and (s := record_seq(label, r.get("id"), kind)) is not None]
    return f"{label}{ID_SEP[kind]}{max(taken, default=0) + 1}"


# Each fact is written once (docs/design/board-messages-events.md). Readers get every record
# whole: they read the board through iter_board_records, which puts back what a line leaves out.
#
# - A message's text is its ``summary`` and nothing else is written.
# - AGENT_FINISHED does not repeat what its AGENT_STARTED says: ``role``, and ``author`` /
#   ``session_id`` unless they changed during the run.
FINISH_FROM_START = ("role", "author", "session_id")


def compact_record(rec: Dict[str, Any], started: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """The record as written to the board: without the fields a reader can put back
    (for AGENT_FINISHED, ``started`` is its AGENT_STARTED). ``rec`` is unchanged."""
    out = dict(rec)
    if out.get("action") == AGENT_FINISHED and started is not None:
        for k in FINISH_FROM_START:
            if k in out and (out[k] is None or out[k] == started.get(k)):
                del out[k]
    return out


def expand_record(rec: Dict[str, Any], starts: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, Any]:
    """The record whole: ``rec`` with what compact_record left out put back (``starts``: the
    AGENT_STARTED records read so far, by id). Returns ``rec`` itself when nothing is missing."""
    action = rec.get("action")
    if action == AGENT_FINISHED and starts:
        s = starts.get(rec.get("started"))  # type: ignore[arg-type]
        missing = [k for k in FINISH_FROM_START if rec.get(k) is None and s and s.get(k) is not None]
        if missing:
            rec = {**rec, **{k: s[k] for k in missing}}  # type: ignore[index]
    return rec


def _iter_committed(f: IO[str], path: Path) -> Iterator[Any]:
    """The parsed lines of a board, a batch's records only once its commit marker is read (without the
    batch fields). A batch still open at the end of the file is skipped; BoardCorrupt when one is
    damaged or cut anywhere else."""
    pending: List[Dict[str, Any]] = []
    batch: Optional[str] = None
    damaged = 0  # line number of an unreadable line inside the open batch
    for lineno, line in enumerate(f, 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            if batch is None:
                log.warning("Skipping corrupt line %s:%d", path, lineno)
            else:
                damaged = damaged or lineno
            continue
        bid = rec.get(BATCH_ID) if isinstance(rec, dict) else None
        if batch is None and bid is None:
            yield rec
            continue
        if damaged or (batch is not None and bid != batch):
            raise BoardCorrupt(f"{path}:{damaged or lineno}: damaged batch {batch!r}")
        if rec.get("action") == BATCH_COMMIT:
            if batch is None or rec.get("count") != len(pending):
                raise BoardCorrupt(f"{path}:{lineno}: batch {bid!r} is incomplete")
            yield from pending
            pending, batch = [], None
            continue
        if rec.get(BATCH_SEQ) != len(pending):
            raise BoardCorrupt(f"{path}:{lineno}: batch {bid!r} is out of sequence")
        batch = bid
        pending.append({k: v for k, v in rec.items() if k not in (BATCH_ID, BATCH_SEQ)})


def iter_board_records(f: IO[str], path: Path) -> Iterator[Dict[str, Any]]:
    """iter_records for a board file: every record whole (expand_record), and only the records of
    committed batches."""
    starts: Dict[str, Dict[str, Any]] = {}
    for rec in _iter_committed(f, path):
        if not isinstance(rec, dict):
            yield rec
            continue
        if rec.get("action") == AGENT_STARTED and isinstance(rec.get("id"), str):
            starts[rec["id"]] = rec
        yield expand_record(rec, starts)


def new_record(kind: str, action: str, rid: str, task: str, **fields: Any) -> Dict[str, Any]:
    """A board record, validated: ``action`` must be an action of ``kind`` (a message cannot
    be written as an event or the other way round), and the kind's and action's required
    fields must be present. ``timestamp`` defaults to now."""
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {KINDS}, got {kind!r}")
    if action not in ACTIONS_BY_KIND[kind]:
        other = next((k for k in KINDS if action in ACTIONS_BY_KIND[k]), None)
        raise ValueError(f"{action} is {'an unknown action' if other is None else f'a {other}'}, "
                         f"not a {kind}")
    sep = ID_SEP[kind]
    if not isinstance(rid, str) or sep not in rid or ID_SEP[MSG if kind == EVENT else EVENT] in rid:
        raise ValueError(f"{kind} id {rid!r} must have the form tN{sep}k")
    rec: Dict[str, Any] = {"id": rid, "task": task, "kind": kind, "action": action}
    clash = sorted(set(fields) & set(rec))
    if clash:
        raise ValueError(f"fields {', '.join(clash)} are set by the board, not the caller")
    rec.update(fields)
    rec.setdefault("timestamp", time.time())
    required = REQUIRED_FIELDS[kind] + (EVENT_FIELDS.get(action, ()) if kind == EVENT
                                        else MESSAGE_FIELDS.get(action, ()))
    missing = [k for k in required if rec.get(k) in (None, "")]
    if missing:
        raise ValueError(f"{action} needs {', '.join(missing)}")
    if kind == MSG and action in SUMMARY_ACTIONS:
        if rec.get("summary") is None:
            raise ValueError(f"{action} needs a summary")
        rec["summary"] = validate_summary(rec["summary"])
    elif action == TASK_CREATED and rec.get("summary") is not None:
        rec["summary"] = validate_summary(rec["summary"])
    elif "summary" in rec:
        raise ValueError(f"{action} has no summary")
    if "refs" in rec:
        rec["refs"] = validate_refs(rec["refs"])
    if action in (TASK_CREATED, "ITEM"):
        _check_declaration(action, rec)
    if action == TASK_UPDATED:
        changes = rec["changes"]
        if not isinstance(changes, dict) or not changes:
            raise ValueError("TASK_UPDATED needs a non-empty changes object")
        unknown = sorted(set(changes) - set(TASK_FIELDS))
        if unknown:
            raise ValueError(f"TASK_UPDATED cannot change {', '.join(unknown)} (fields: {', '.join(TASK_FIELDS)})")
        if "title" in changes:
            changes["title"] = validate_title(changes["title"], "the task title")
        if "goal" in changes:
            changes["goal"] = validate_goal(changes["goal"])
        if "constraints" in changes:
            changes["constraints"] = validate_constraints(changes["constraints"])
        if changes.get("run") not in (None, "draft", "running", "paused"):
            raise ValueError("run must be draft, running or paused")
        mx = changes.get("max_attempts")
        if mx is not None and (isinstance(mx, bool) or not isinstance(mx, int) or mx < 1):
            raise ValueError("max_attempts must be a positive integer (or null to use each item's own)")
        models = changes.get("models")
        if models is not None and (not isinstance(models, dict) or not all(
                isinstance(k, str) and k and isinstance(v, str) and v for k, v in models.items())):
            raise ValueError("models must be an object of role -> model name")
        lk = changes.get("links")
        if lk is not None:
            if not (isinstance(lk, list) and all(isinstance(x, dict) and x.get("type") in LINK_TYPES
                                                 and isinstance(x.get("task"), str) and x["task"] for x in lk)):
                raise ValueError(f"links must be a list of {{type, task}} with type one of {', '.join(LINK_TYPES)}")
        mg = changes.get("merge")
        if mg is not None and not (isinstance(mg, dict) and isinstance(mg.get("commit"), str) and mg["commit"]):
            raise ValueError("merge must be an object with a commit")
    if action == ITEM_UPDATED and not (isinstance(rec["changes"], dict) and rec["changes"]):
        raise ValueError("ITEM_UPDATED needs a non-empty changes object")
    return rec


def _check_declaration(action: str, rec: Dict[str, Any]) -> None:
    """Validate current item prompts, historical declarations and task metadata."""
    if action == "ITEM" and "input_prompt" in rec:
        validate_input_prompt(rec["input_prompt"])
        for name in ("title", "goal", "constraints", "form", "payload", "target"):
            if name in rec:
                raise ValueError(f"an ITEM with input_prompt has no {name}")
        return
    what = "the task title" if action == TASK_CREATED else "the item title"
    rec["title"] = validate_title(rec.get("title"), what)
    goal = validate_goal(rec.get("goal", ""))
    if action == TASK_CREATED or goal:
        rec["goal"] = goal
    else:
        rec.pop("goal", None)
    cons = validate_constraints(rec.get("constraints"))
    if action == TASK_CREATED or cons:
        rec["constraints"] = cons
    else:
        rec.pop("constraints", None)
    if action == "ITEM":
        for gone in ("payload", "target", "summary"):
            if gone in rec:
                raise ValueError(f"an ITEM has no {gone}: declare it with title, goal, constraints and refs")
        if not rec.get("refs"):
            rec.pop("refs", None)
    elif "target" in rec:
        raise ValueError("a task has no target: its goal says what it is for")


def apply_task_changes(meta: Dict[str, Any], changes: Dict[str, Any]) -> Dict[str, Any]:
    """Fold a TASK_UPDATED ``changes`` object into task metadata ``meta`` (in place)."""
    for k, v in changes.items():
        if k in TASK_FIELDS and k not in SETTINGS_COPIES:
            meta[k] = list(v) if isinstance(v, list) else dict(v) if isinstance(v, dict) else v
    return meta


def validate_task_id(task: Any) -> str:
    if not isinstance(task, str) or not TASK_ID_RE.match(task):
        raise ValueError(
            f"invalid task id {task!r}: a task id is {TASK_PREFIX}<n> (e.g. {TASK_PREFIX}12); "
            f"omit --task to get the next number")
    return task


def deterministic_learning_id(
    source_id: str, index: int, resolve_seq: Optional[int] = None
) -> str:
    """Deterministic 48-bit ID derived from (source_id, index, [resolve_seq]) for idempotent
    two-file crash recovery (N6)."""
    key = f"{source_id}:r{resolve_seq}:{index}" if resolve_seq is not None else f"{source_id}:{index}"
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]
    return f"e_{digest}"


def xml_section(tag: str, content: Any, *, untrusted: bool = False, **attrs: Any) -> str:
    """Wrap text or a line iterable in a flat ``<tag>...</tag>`` XML block (omitting empty attrs).
    When ``untrusted`` is True, neutralize literal ``<tag>`` / ``</tag>`` occurrences in the body."""
    body = content if isinstance(content, str) else "\n".join(content)
    body = body.strip("\n")
    if untrusted:
        # A quoted message must not be able to introduce another handoff section.
        names = rf"(?:{re.escape(tag)}|assignment|handoff_note|ruling|changes|materials|task_index|input_refs|decisions)"
        body = re.sub(rf"</\s*({names})\s*>", lambda m: f"<\\/{m[1]}>", body, flags=re.I)
        body = re.sub(rf"<\s*({names})(?=[\s>/])", lambda m: f"<\\{m[1]}", body, flags=re.I)
    attr_str = "".join(f' {k}="{html.escape(str(v), quote=True)}"' for k, v in attrs.items() if v not in (None, ""))
    return f"<{tag}{attr_str}>\n{body}\n</{tag}>"


# Aliases for compatibility
new_event_id = new_memory_id
_write_locked = write_locked
_append = append_record
_iter_records = iter_records
_new_memory_id = new_memory_id
_new_event_id = new_memory_id
_new_task_id = new_task_id
