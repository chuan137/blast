"""The two stages and where their output goes.

    Gate      light model, yes/no: is anything in this turn worth remembering?
    Writer    real model, only for a yes: the memories themselves (JSON), checked against
              the existing memories closest to the turn
    StagingSink   keeps memories as candidates in the project's staging store (the pipeline's default)
    MemorySink  commits memories to blast long-term memory (BlastEngine.push_event)
    JsonlSink   appends them to a file instead (dry runs, evaluation)

The prompts and the output form come from the ltm skill (skill.py) unless given per call or instance.
A model's answer is first tidied here (bare forms, case, whitespace, duplicates, lengths), then
checked against the form (form.py).
"""
from __future__ import annotations

import json
import logging
import re
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from ..core.common import xml_section
from ..memory import (
    CATEGORIES,
    MAX_SUMMARY_CHARS,
    Memory,
    format_memory_bullets as _related_block,
)
from ..memory.freshness import memory_source
from ..memory.staging import StagingStore
from ..setup.projects import PROJECT_ID_RE, list_projects
from ..extract.scan import COLLECTOR, LEAD
from ..extract.textstream import _KNOWN, _redact, env_secrets, has_credential
from ..extract.turns import clip
from .engines import EngineError, LLMEngine, parse_json, timed
from .form import PipelineForm
from .skill import load_skill

log = logging.getLogger("blast.pipeline")

PARENT_LINE = "the request below was written by the parent agent, not typed by the user"  # only a subagent's first message is the parent's task (parent_task), not its later ones nor a mislabelled typed prompt


def _day(ended: Any) -> str:
    """The local calendar day of a turn's end time; "unknown" without a usable one, never today."""
    try:
        return "unknown" if ended is None else time.strftime("%Y-%m-%d", time.localtime(ended))
    except (TypeError, ValueError, OverflowError, OSError):
        return "unknown"


def render_turn(turn: Dict[str, Any], max_chars: int) -> str:
    """A turn as the stages read it: metadata, the request, and the transcript in XML tags."""
    facts = [f"turn ended: {_day(turn.get('ended'))}"]
    if turn.get("agent"):
        facts.append(f"agent: {turn['agent']}")
    if turn.get("project"):
        facts.append(f"project: {turn['project']}")
    if turn.get("cwd"):
        facts.append(f"directory: {turn['cwd']}")
    tools = turn.get("tools") or {}
    if tools:
        facts.append("tools used: " + ", ".join(f"{k}x{v}" for k, v in sorted(tools.items())))
    if turn.get("tool_errors"):
        facts.append(f"tool calls that failed: {turn['tool_errors']}")
    if turn.get("incomplete"):
        facts.append("the turn did not finish (interrupted or still running when captured)")
    if turn.get("parent_task"):
        facts.append(PARENT_LINE)
    user = (turn.get("user") or "").strip() or "(no new user message: the agent continued on its own)"
    blocks = [xml_section("turn_metadata", facts, untrusted=True)]
    blocks.append(xml_section("user_request", clip(user, 4000), untrusted=True))
    blocks.append(xml_section("transcript", clip(turn.get("transcript") or "", max_chars), untrusted=True))
    return "\n\n".join(blocks)


# -- gate ----------------------------------------------------------------------------------

@dataclass
class Verdict:
    keep: bool
    reason: str
    engine: str
    seconds: float = 0.0
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {k: v for k, v in asdict(self).items() if v is not None}


_YES_NO = re.compile(r"^\W*(yes|no|true|false)\b[\s:,.\-]*(.*)", re.I | re.S)


_GATE_FORM = PipelineForm.from_dict({"schema_version": 2, "fields": {"output": [
    {"name": "verdict", "type": "choice", "options": ["keep", "drop"], "required": True},
    {"name": "reason", "type": "text"}]}})


def _verdict(text: str) -> Tuple[Optional[bool], str]:
    """(keep, reason) as the gate worded it: the JSON it was asked for, or a bare yes/no."""
    try:
        d = parse_json(text)
    except ValueError:
        d = None
    if isinstance(d, dict):
        val = d.get("keep", d.get("answer", d.get("verdict")))
        if isinstance(val, bool):
            return val, str(d.get("reason") or "").strip()
        if isinstance(val, str) and val.strip().lower() in ("yes", "no", "true", "false"):
            return val.strip().lower() in ("yes", "true"), str(d.get("reason") or "").strip()
    m = _YES_NO.match(text or "")
    if m:
        return m.group(1).lower() in ("yes", "true"), " ".join(m.group(2).split())[:200]
    return None, ""


def parse_verdict(text: str) -> Tuple[bool, str]:
    """(keep, reason) from the gate's answer; ValueError if it gives no verdict."""
    keep, reason = _verdict(text)
    if keep is None:
        raise ValueError(f"gate answer is neither JSON nor yes/no: {(text or '')[:200]!r}")
    values, _ = _GATE_FORM.check_output({"verdict": "keep" if keep else "drop", "reason": reason}, {})
    return values["verdict"] == "keep", values.get("reason", "")


class _Prompted:
    """A stage whose system prompt is the skill's, unless one was given."""

    _skill_prompt = ""  # the Skill attribute holding this stage's prompt

    def __init__(self, system: Optional[str]):
        self.system = system or None

    def load_system(self) -> str:
        return self.system or getattr(load_skill("ltm", builtin=True), self._skill_prompt)


class Gate(_Prompted):
    """Stage 1. ``on_error`` decides what a failed gate call means: "retry" (default: the error is
    raised and the pipeline retries the unit), "drop" or "keep"."""

    _skill_prompt = "gate_prompt"

    def __init__(self, engine: LLMEngine, *, system: Optional[str] = None, max_chars: int = 12000,
                 max_tokens: int = 200, on_error: str = "retry"):
        if on_error not in ("retry", "drop", "keep"):
            raise ValueError("on_error must be 'retry', 'drop' or 'keep'")
        self.engine = engine
        super().__init__(system)
        self.max_chars = max_chars
        self.max_tokens = max_tokens
        self.on_error = on_error

    def __call__(self, turn: Dict[str, Any], system: Optional[str] = None) -> Verdict:
        if not (turn.get("user") or "").strip() and not (turn.get("transcript") or "").strip():
            return Verdict(False, "empty turn", "rules")
        t0 = time.perf_counter()
        try:
            text, secs = timed(self.engine, system or self.load_system(), render_turn(turn, self.max_chars),
                               self.max_tokens)
            keep, reason = parse_verdict(text)
        except (EngineError, ValueError) as e:
            if self.on_error == "retry":
                raise
            return Verdict(self.on_error == "keep", f"gate failed ({self.on_error})", self.engine.name,
                           round(time.perf_counter() - t0, 3), error=str(e))
        return Verdict(keep, reason, self.engine.name, secs)


# -- writer --------------------------------------------------------------------------------


def _tidy(item: Any) -> Any:
    """One memory as the writer worded it, in the form's terms. What cannot be read is left out, or
    left as it is, for the form to refuse."""
    if isinstance(item, str):
        item = {"summary": item}
    if not isinstance(item, dict):
        return item
    strings = lambda key: item[key] if isinstance(item.get(key), list) else []  # noqa: E731
    out: Dict[str, Any] = {}
    # line breaks become one space, the ends are trimmed; spaces inside a line are the writer's
    lines = str(item.get("summary") or "").splitlines()
    summary = " ".join(line.strip() for line in lines if line.strip())
    if summary:
        out["summary"] = summary
    category = str(item.get("category") or "").strip().lower()
    if category:
        out["category"] = category
    out["tags"] = [str(t).strip().lower() for t in strings("tags") if str(t).strip()][:8]
    out["supersedes"] = list(dict.fromkeys(s for s in strings("supersedes") if isinstance(s, str) and s.strip()))
    return out


def parse_memories(text: str, allowed_supersedes: Sequence[str], limit: Optional[int] = None,
                   form: Optional[PipelineForm] = None, warnings: Optional[List[str]] = None) -> List[Memory]:
    """The memories in a writer's answer, checked against ``form`` (the built-in ltm form if None).
    ``limit`` replaces the form's max_items. What the form dropped is appended to ``warnings``.
    ValueError for an unreadable answer, or one with memories of which none is valid."""
    data = parse_json(text)
    items = data.get("memories") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("writer answer has no memories list")
    form = form or load_skill("ltm", builtin=True).form
    if limit is not None:
        form = form.with_max_items("memories", limit)
    declared = {f.name for f in form.outputs[0].fields}
    tidy, seen = [], set()
    for item in map(_tidy, items):
        if isinstance(item, dict):
            item = {k: v for k, v in item.items() if k in declared}
            key = " ".join(item.get("summary", "").split()).lower()  # whitespace does not make a new memory
            if key:
                if key in seen:
                    continue
                seen.add(key)
                item["summary"] = item["summary"][:MAX_SUMMARY_CHARS]
        tidy.append(item)
    # Only memories the writer was shown can be superseded: never retire one blindly.
    values, found = form.check_output({"memories": tidy}, {"related": [{"id": i} for i in allowed_supersedes]})
    if warnings is not None:
        warnings.extend(found)
    return [Memory(m["summary"], m.get("category") or "observation", m.get("tags") or [],
                   m.get("supersedes") or []) for m in values.get("memories", [])]


class Writer(_Prompted):
    """Stage 2. Raises EngineError / ValueError when the model fails or answers garbage."""

    _skill_prompt = "main_prompt"

    def __init__(self, engine: LLMEngine, *, system: Optional[str] = None, max_chars: int = 30000,
                 max_tokens: int = 1500, max_memories: Optional[int] = None):
        self.engine = engine
        super().__init__(system)
        self.max_chars = max_chars
        self.max_tokens = max_tokens
        self.max_memories = max_memories  # None: the form's max_items

    def __call__(self, turn: Dict[str, Any], related: Sequence[Dict[str, Any]],
                 verdict: Optional[Verdict] = None, system: Optional[str] = None,
                 form: Optional[PipelineForm] = None,
                 warnings: Optional[List[str]] = None) -> Tuple[List[Memory], float]:
        reason = verdict.reason if verdict else "(no gate)"
        prompt = "\n\n".join([
            xml_section("gate_verdict", reason, untrusted=True),
            xml_section("existing_memories", _related_block(related), untrusted=True),
            render_turn(turn, self.max_chars),
        ])
        text, secs = timed(self.engine, system or self.load_system(), prompt, self.max_tokens)
        memories = parse_memories(text, [m["id"] for m in related], self.max_memories, form, warnings)
        return memories, secs


# -- sinks ---------------------------------------------------------------------------------

def _visible(eng: Any) -> Any:
    """Whether a memory record may be shown to, or superseded by, a turn of ``eng``'s project: its own
    memories, and global ones (no project_id, and not under a repository only another project has)."""
    mine = set(eng.project.repos) if eng.project else set()
    theirs = {r for p in list_projects(eng.root) if p.id != eng.project_id for r in p.repos}

    def visible(record: Dict[str, Any]) -> bool:
        owner = record.get("project_id")
        if owner:
            return owner == eng.project_id
        return record.get("repo") not in theirs

    return visible


def _engine_for(engines: Dict[str, Any], turn: Dict[str, Any], home: Path, embedder: Any) -> Any:
    """The engine of the turn's project, cached in ``engines``. An unknown project gets the unscoped one,
    which is not cached under its name (it may be registered later); a transcript turn gets none."""
    from ..core import BlastEngine
    project = turn.get("project") or ""
    eng = engines.get(project)
    if eng is None:
        try:
            eng = engines[project] = BlastEngine(str(home), embedder=embedder, project=project)
        except ValueError:  # unknown project
            log.warning("pipeline: project %r is not registered in %s", project, home)
    if turn.get("collector") == COLLECTOR and (eng is None or eng.project_id != project):
        raise ValueError(f"project {project!r} is not registered: a transcript turn is never handled unscoped")
    if eng is None:
        if "" not in engines:
            engines[""] = BlastEngine(str(home), embedder=embedder, project="")
        eng = engines[""]
    return eng


def _related(eng: Any, turn: Dict[str, Any], k: int) -> List[Dict[str, Any]]:
    query = "\n".join(x for x in ((turn.get("user") or "")[:1500], (turn.get("transcript") or "")[-1500:]) if x)
    if not query.strip():
        return []
    return eng.query_memories(query, top_k=k, where=_visible(eng))


def _older(records: Dict[str, Dict[str, Any]], ids: Sequence[str], ended: float) -> List[str]:
    """Those of ``ids`` whose source ended before ``ended``; a memory without a source end counts from
    when it was written."""
    out = []
    for i in ids:
        record = records.get(i)
        if record is None:
            continue
        at = (record.get("payload") or {}).get("ended") or record.get("timestamp")
        if at is not None and at < ended:
            out.append(i)
    return out


class MemorySink:
    """blast long-term memory. Ids are derived from the turn, so handling the same turn
    again (a crash before the cursor moved, a replay) rewrites nothing."""

    name = "ltm"

    def __init__(self, home: Union[str, Path], embedder: Any = None, author: str = "curator"):
        self.home = Path(home)
        self.embedder = embedder
        self.author = author
        self._engines: Dict[str, Any] = {}

    def engine(self, turn: Dict[str, Any]):
        return _engine_for(self._engines, turn, self.home, self.embedder)

    def _records(self, turn: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """Every memory in the store by id, retired ones included."""
        return self.engine(turn)._get_fold_cache()["memories"]

    def existing(self, turn: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The memories already written for this turn."""
        from ..core import BlastEngine
        records, out = self._records(turn), []
        while True:
            eid = BlastEngine.deterministic_learning_id(f"pipeline:{turn['turn_id']}", len(out))
            rec = records.get(eid)
            if rec is None:
                return out
            out.append({"id": eid, "created": False, "summary": rec.get("summary"),
                        "category": rec.get("category"), "tags": rec.get("tags") or [], "supersedes": []})

    def visible(self, turn: Dict[str, Any], ids: Sequence[str]) -> List[str]:
        """Those of ``ids`` this turn's project may be shown."""
        records, shown = self._records(turn), _visible(self.engine(turn))
        return [i for i in ids if i in records and shown(records[i])]

    def supersedable(self, turn: Dict[str, Any], ids: Sequence[str]) -> List[str]:
        """Those of ``ids`` this turn may supersede: visible to its project, from an earlier source."""
        if turn.get("ended") is None:
            return []
        records, visible = self._records(turn), _visible(self.engine(turn))
        return _older(records, [i for i in ids if i in records and visible(records[i])], turn["ended"])

    def related(self, turn: Dict[str, Any], k: int = 5) -> List[Dict[str, Any]]:
        return _related(self.engine(turn), turn, k)

    def write(self, turn: Dict[str, Any], memories: Sequence[Memory], verdict: Optional[Verdict] = None,
              ref: Optional[int] = None) -> List[Dict[str, Any]]:
        from ..core import BlastEngine, SupersedeError
        eng = self.engine(turn)
        source = memory_source(turn.get("cwd"), observed_at=turn.get("ended"),
                               task=turn.get("task"), item=turn.get("item"))
        repo = Path(source["repo"]).name if source.get("repo") else (
            eng.project.repo if eng.project else None)
        out = []
        for i, m in enumerate(memories):
            eid = BlastEngine.deterministic_learning_id(f"pipeline:{turn['turn_id']}", i)
            kwargs = dict(category=m.category, author=self.author, repo=repo, project_id=eng.project_id,
                          session_id=turn.get("session_id"), event_id=eid, exist_ok=True, tags=m.tags,
                          payload={"origin": "curator", "via": "pipeline", "turn_id": turn["turn_id"],
                                   "gate": verdict.reason if verdict else None, "bus_ref": ref,
                                   **({"ended": turn["ended"]} if turn.get("ended") is not None else {}),
                                   **({"source": source} if source else {})})
            try:
                got = eng.push_memory(m.summary, supersedes=m.supersedes or None, **kwargs)
            except SupersedeError as e:  # the target was retired meanwhile: keep the memory, drop the link
                log.warning("pipeline: %s: cannot supersede %s (%s); writing without", eid, m.supersedes, e)
                got = eng.push_memory(m.summary, **kwargs)
            created = bool(getattr(eng, "_last_event_created", True))
            if not created and m.supersedes:
                self._finish_supersedes(turn, got, m)
            out.append({"id": got, "created": created, **m.to_dict()})
        return out

    def _finish_supersedes(self, turn: Dict[str, Any], eid: str, m: Memory) -> None:
        """A crash between a memory and its SUPERSEDE records leaves the old ones active: retire them.
        Only for the same text: a different answer under this id retires nothing."""
        from ..core import SupersedeError
        eng, records = self.engine(turn), self._records(turn)
        new = records.get(eid)
        if new is None or new.get("summary") != m.summary or new.get("status") != "ACTIVE":
            return
        for old in m.supersedes:
            if old != eid and records.get(old, {}).get("status") == "ACTIVE":
                try:
                    eng.supersede_memory(old, new_id=eid, reason=f"Superseded by {eid}", author=self.author)
                except SupersedeError as e:
                    log.warning("pipeline: %s: cannot supersede %s (%s)", eid, old, e)


USER_EXCERPT_CHARS, TRANSCRIPT_EXCERPT_CHARS = 2000, 4000


def _excerpt(text: Any, limit: int) -> str:
    """Redacted first, then cut: a cut credential would match no rule."""
    text = _redact(str(text or "").strip())
    return text if len(text) <= limit else clip(text, limit - 40)  # room for clip's marker


def _secret_tag(tag: str) -> bool:
    """Tags arrive lowercased, so a known env value is looked for in either case."""
    return has_credential(tag) or any(v.lower() in tag.lower() for v in _KNOWN.get())


def _holds_secret(summary: str, tags: Sequence[str]) -> bool:
    return has_credential(summary) or any(map(_secret_tag, tags))


def redact_memory(memory: Memory) -> Memory:
    """The memory with its credentials blanked, so it can be saved before the sink sees it; the sink
    still refuses it. The caller holds ``env_secrets``."""
    return Memory(_redact(memory.summary), memory.category,
                  ["[REDACTED]" if _secret_tag(t) else t for t in memory.tags], memory.supersedes)


def staging_candidate(cid: str, turn: Dict[str, Any], memory: Memory, *, project: Optional[str],
                      source: Dict[str, Any], gate_reason: Optional[str]) -> Optional[Dict[str, Any]]:
    """The candidate as stored; None if its id, category, summary, tags or supersedes hold a credential.
    The caller holds ``env_secrets``."""
    if _holds_secret(memory.summary, memory.tags) or any(
            _secret_tag(str(v)) for v in (cid, memory.category, *memory.supersedes)):
        return None
    safe = lambda v: _redact(v) if isinstance(v, str) else v  # noqa: E731
    return {"id": cid, "project": project, "summary": memory.summary, "category": memory.category,
            "tags": list(memory.tags), "proposed_supersedes": list(memory.supersedes),
            "ended": turn.get("ended"), "created": time.time(), "gate_reason": safe(gate_reason),
            "source": {k: safe(v) for k, v in source.items()},
            "excerpt": {"user": _excerpt(turn.get("user"), USER_EXCERPT_CHARS),
                        "transcript": _excerpt(turn.get("transcript"), TRANSCRIPT_EXCERPT_CHARS)}}


class StagingSink(MemorySink):
    """Candidates for the audit, not long-term memory. The existing memories are still read from the
    official store, and a supersede is only proposed. Ids are those MemorySink would have used."""

    name = "staging"

    def __init__(self, home: Union[str, Path], embedder: Any = None, author: str = "curator"):
        super().__init__(home, embedder=embedder, author=author)
        self.refused = 0  # memories refused because summary or tags hold a credential

    def store(self, turn: Dict[str, Any]) -> StagingStore:
        if turn.get("collector") == COLLECTOR:
            self.engine(turn)  # raises for an unregistered project: never staged unscoped
        project = turn.get("project")
        return StagingStore(self.home, project if project and PROJECT_ID_RE.match(project) else None)

    def existing(self, turn: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The candidates staged for this turn, and the memories already written for it."""
        out = [{"id": r["id"], "created": False, "summary": r.get("summary"), "category": r.get("category"),
                "tags": r.get("tags") or [], "supersedes": []}
               for r in self.store(turn).records()
               if (r.get("source") or {}).get("turn_id") == turn["turn_id"]]
        have = {r["id"] for r in out}
        return out + [r for r in super().existing(turn) if r["id"] not in have]

    def write(self, turn: Dict[str, Any], memories: Sequence[Memory], verdict: Optional[Verdict] = None,
              ref: Optional[int] = None) -> List[Dict[str, Any]]:
        from ..core import BlastEngine
        store = self.store(turn)
        anchor = memory_source(turn.get("cwd"), observed_at=turn.get("ended"))
        kind = (turn.get("role") if turn.get("task") else LEAD) if turn.get("collector") == COLLECTOR else None
        source = {"turn_id": turn["turn_id"], "bus_ref": ref, "session_id": turn.get("session_id"),
                  "agent": turn.get("agent"), "input": kind, "role": turn.get("role"), "task": turn.get("task"),
                  "item": turn.get("item"), "repo": anchor.get("repo"), "commit": anchor.get("commit")}
        official = self._records(turn)
        candidates, accepted = [], []
        with env_secrets(self.home):
            for i, m in enumerate(memories):
                cid = BlastEngine.deterministic_learning_id(f"pipeline:{turn['turn_id']}", i)
                candidate = staging_candidate(cid, turn, m, project=store.project, source=source,
                                              gate_reason=verdict.reason if verdict else None)
                if candidate is None:
                    self.refused += 1
                    log.warning("pipeline: %s: not staged, it holds a credential", cid)
                    continue
                accepted.append((cid, m))
                if cid not in official:
                    candidates.append(candidate)
        added = set(store.add_many(candidates))
        return [{"id": cid, "created": cid in added, **m.to_dict()} for cid, m in accepted]


class JsonlSink:
    """Appends what would have been written to a file; queries the real store for context."""

    name = "jsonl"

    def __init__(self, path: Union[str, Path], home: Optional[Union[str, Path]] = None,
                 embedder: Any = None):
        self.path = Path(path)
        self.home = Path(home).expanduser() if home is not None else None
        self.embedder = embedder
        self._engines: Dict[str, Any] = {}

    def related(self, turn: Dict[str, Any], k: int = 5) -> List[Dict[str, Any]]:
        if self.home is None:
            return []
        return _related(self._engine(turn), turn, k)

    def visible(self, turn: Dict[str, Any], ids: Sequence[str]) -> List[str]:
        if self.home is None:
            return list(ids)
        eng = self._engine(turn)
        records, shown = eng._get_fold_cache()["memories"], _visible(eng)
        return [i for i in ids if i in records and shown(records[i])]

    def supersedable(self, turn: Dict[str, Any], ids: Sequence[str]) -> List[str]:
        """As MemorySink's, against the store and the memories already in the file."""
        if turn.get("ended") is None:
            return []
        records: Dict[str, Dict[str, Any]] = {}
        if self.home is not None:
            eng = self._engine(turn)
            visible = _visible(eng)
            records = {i: r for i, r in eng._get_fold_cache()["memories"].items() if visible(r)}
        for i, line in self._lines().items():
            if line.get("project") == turn.get("project") and line.get("ended") is not None:
                records[i] = {"payload": {"ended": line["ended"]}}
        return _older(records, ids, turn["ended"])

    def _engine(self, turn: Dict[str, Any]) -> Any:
        return _engine_for(self._engines, turn, self.home, self.embedder)

    def _lines(self) -> Dict[str, Dict[str, Any]]:
        out: Dict[str, Dict[str, Any]] = {}
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                try:
                    rec = json.loads(line)
                    out[rec["id"]] = rec
                except (ValueError, KeyError, TypeError):
                    continue
        return out

    def existing(self, turn: Dict[str, Any]) -> List[Dict[str, Any]]:
        """The memories the file already holds for this turn."""
        from ..core import BlastEngine
        lines, out = self._lines(), []
        while True:
            eid = BlastEngine.deterministic_learning_id(f"pipeline:{turn['turn_id']}", len(out))
            if eid not in lines:
                return out
            out.append({**lines[eid], "created": False})

    def write(self, turn: Dict[str, Any], memories: Sequence[Memory], verdict: Optional[Verdict] = None,
              ref: Optional[int] = None) -> List[Dict[str, Any]]:
        from ..core import BlastEngine
        source = memory_source(turn.get("cwd"), observed_at=turn.get("ended"),
                               task=turn.get("task"), item=turn.get("item"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        out, have = [], self._lines()
        torn = self.path.exists() and self.path.stat().st_size and not self.path.read_bytes().endswith(b"\n")
        with open(self.path, "a", encoding="utf-8") as f:
            if torn:
                f.write("\n")
            for i, m in enumerate(memories):
                rec = {"id": BlastEngine.deterministic_learning_id(f"pipeline:{turn['turn_id']}", i),
                       "turn_id": turn["turn_id"], "project": turn.get("project"),
                       **({"ended": turn["ended"]} if turn.get("ended") is not None else {}),
                       **({"source": source} if source else {}), **m.to_dict()}
                new = rec["id"] not in have
                if new:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                out.append({**rec, "created": new})
        return out


__all__ = ["CATEGORIES", "Gate", "JsonlSink", "Memory", "MemorySink", "StagingSink", "Verdict", "Writer", "parse_memories",
           "parse_verdict", "render_turn"]
