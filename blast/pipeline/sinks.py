"""Where a pipeline's output goes. Each sink kind of pipeline.yaml is registered here.

    memory  MemorySink  commits memories to blast long-term memory (BlastEngine.push_event)
    jsonl   JsonlSink   appends them to a file instead (dry runs, evaluation)

``deliver`` writes one finished unit of a declared pipeline; its ids derive from the unit, so
writing it again adds nothing.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Sequence, Union

from ..memory import Memory
from ..memory.freshness import memory_source
from ..setup.projects import list_projects
from ..extract.scan import COLLECTOR

if TYPE_CHECKING:
    from .stages import Verdict

log = logging.getLogger("blast.pipeline")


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

    def deliver(self, record: Mapping[str, Any]) -> List[str]:
        """Write the ``memories`` of the unit's last output; the memory ids."""
        source = dict(record.get("source") or {})
        turn = {**source, "turn_id": f"{record['pipeline']}:{record['id']}"}
        memories = [Memory(m["summary"], m.get("category") or "observation", list(m.get("tags") or []),
                           list(m.get("supersedes") or [])) for m in (record.get("output") or {}).get("memories") or []]
        for m in memories:
            if m.supersedes:
                m.supersedes = self.supersedable(turn, m.supersedes)
        return [w["id"] for w in self.write(turn, memories)]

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

    def deliver(self, record: Mapping[str, Any]) -> List[str]:
        """Append the unit's stage outputs as one line, once. No memory is written."""
        if record["id"] in self._lines():
            return []
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            if self._torn():
                f.write("\n")
            f.write(json.dumps({k: v for k, v in record.items() if k != "source"}, ensure_ascii=False) + "\n")
        return []

    def _torn(self) -> bool:
        """Whether a crash left the last line unfinished."""
        return bool(self.path.exists() and self.path.stat().st_size and not self.path.read_bytes().endswith(b"\n"))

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
        torn = self._torn()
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


# -- registry ------------------------------------------------------------------------------

# kind -> factory(home=, path=, embedder=); ``path`` is the file a file sink appends to
SINKS: Dict[str, Callable[..., Any]] = {}


def register_sink(kind: str, factory: Callable[..., Any]) -> None:
    if kind in SINKS:
        raise ValueError(f"sink {kind!r} is already registered")
    SINKS[kind] = factory


def build_sink(kind: str, *, home: Union[str, Path], path: Optional[Union[str, Path]] = None,
               embedder: Any = None) -> Any:
    """A sink of ``kind``; ValueError if none is registered."""
    if kind not in SINKS:
        raise ValueError(f"sink {kind!r} is not available (registered: {', '.join(sorted(SINKS))})")
    return SINKS[kind](home=home, path=path, embedder=embedder)


register_sink("memory", lambda *, home, path, embedder: MemorySink(home, embedder=embedder))
register_sink("jsonl", lambda *, home, path, embedder: JsonlSink(path, home=home, embedder=embedder))


__all__ = ["JsonlSink", "MemorySink", "SINKS", "build_sink", "register_sink"]
