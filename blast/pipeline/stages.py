"""The two stages and where their output goes.

    Gate      light model, yes/no: is anything in this turn worth remembering?
    Writer    real model, only for a yes: the memories themselves (JSON), checked against
              the existing memories closest to the turn
    MemorySink  commits memories to blast long-term memory (BlastEngine.push_event)
    JsonlSink   appends them to a file instead (dry runs, evaluation)

Prompts live in blast/prompts/pipeline/ (gate.md, writer.md) and can be replaced per instance.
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
from ..core.memory import (
    CATEGORIES,
    MAX_SUMMARY_CHARS,
    Memory,
    format_memory_bullets as _related_block,
)
from ..core.freshness import memory_source
from ..extract.turns import clip
from .engines import EngineError, LLMEngine, parse_json, timed

log = logging.getLogger("blast.pipeline")

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts" / "pipeline"
GATE_PROMPT = PROMPTS_DIR / "gate.md"
WRITER_PROMPT = PROMPTS_DIR / "writer.md"


PARENT_LINE = "the request below was written by the parent agent, not typed by the user"  # only a subagent's first message is the parent's task (parent_task), not its later ones nor a mislabelled typed prompt


def render_turn(turn: Dict[str, Any], max_chars: int) -> str:
    """A turn as the stages read it: metadata, the request, and the transcript in XML tags."""
    facts = []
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
    blocks = []
    if facts:
        blocks.append(xml_section("turn_metadata", facts, untrusted=True))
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


def parse_verdict(text: str) -> Tuple[bool, str]:
    """(keep, reason) from the gate's answer: the JSON it was asked for, or a bare yes/no."""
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
    raise ValueError(f"gate answer is neither JSON nor yes/no: {(text or '')[:200]!r}")


class _Prompted:
    """A stage whose system prompt comes from a file, re-read for every attempt, unless one was given."""

    def _init_prompt(self, system: Optional[str], path: Path) -> None:
        self._prompt_path = None if system else path
        self.system = system or path.read_text(encoding="utf-8")

    def load_system(self) -> str:
        return self._prompt_path.read_text(encoding="utf-8") if self._prompt_path else self.system


class Gate(_Prompted):
    """Stage 1. ``on_error`` decides what a failed gate call means: "retry" (default: the error is
    raised and the pipeline retries the unit), "drop" or "keep"."""

    def __init__(self, engine: LLMEngine, *, system: Optional[str] = None, max_chars: int = 12000,
                 max_tokens: int = 200, on_error: str = "retry"):
        if on_error not in ("retry", "drop", "keep"):
            raise ValueError("on_error must be 'retry', 'drop' or 'keep'")
        self.engine = engine
        self._init_prompt(system, GATE_PROMPT)
        self.max_chars = max_chars
        self.max_tokens = max_tokens
        self.on_error = on_error

    def __call__(self, turn: Dict[str, Any], system: Optional[str] = None) -> Verdict:
        if not (turn.get("user") or "").strip() and not (turn.get("transcript") or "").strip():
            return Verdict(False, "empty turn", "rules")
        t0 = time.perf_counter()
        try:
            text, secs = timed(self.engine, system or self.system, render_turn(turn, self.max_chars),
                               self.max_tokens)
            keep, reason = parse_verdict(text)
        except (EngineError, ValueError) as e:
            if self.on_error == "retry":
                raise
            return Verdict(self.on_error == "keep", f"gate failed ({self.on_error})", self.engine.name,
                           round(time.perf_counter() - t0, 3), error=str(e))
        return Verdict(keep, reason, self.engine.name, secs)


# -- writer --------------------------------------------------------------------------------


def parse_memories(text: str, allowed_supersedes: Sequence[str], limit: int) -> List[Memory]:
    data = parse_json(text)
    items = data.get("memories") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise ValueError("writer answer has no memories list")
    allowed = set(allowed_supersedes)
    out: List[Memory] = []
    seen = set()
    for it in items:
        if isinstance(it, str):
            it = {"summary": it}
        if not isinstance(it, dict):
            continue
        summary = " ".join(str(it.get("summary") or "").split())
        if not summary or summary.lower() in seen:
            continue
        seen.add(summary.lower())
        cat = str(it.get("category") or "observation").strip().lower()
        tags = [str(t).strip().lower() for t in (it.get("tags") or []) if str(t).strip()][:8]
        # Only memories the writer was shown can be superseded: never retire one blindly.
        sup = [s for s in (it.get("supersedes") or []) if isinstance(s, str) and s in allowed]
        out.append(Memory(summary[:MAX_SUMMARY_CHARS], cat if cat in CATEGORIES else "observation", tags,
                          list(dict.fromkeys(sup))))
        if len(out) >= limit:
            break
    return out


class Writer(_Prompted):
    """Stage 2. Raises EngineError / ValueError when the model fails or answers garbage."""

    def __init__(self, engine: LLMEngine, *, system: Optional[str] = None, max_chars: int = 30000,
                 max_tokens: int = 1500, max_memories: int = 3):
        self.engine = engine
        self._init_prompt(system, WRITER_PROMPT)
        self.max_chars = max_chars
        self.max_tokens = max_tokens
        self.max_memories = max_memories

    def __call__(self, turn: Dict[str, Any], related: Sequence[Dict[str, Any]],
                 verdict: Optional[Verdict] = None, system: Optional[str] = None) -> Tuple[List[Memory], float]:
        reason = verdict.reason if verdict else "(no gate)"
        prompt = "\n\n".join([
            xml_section("gate_verdict", reason, untrusted=True),
            xml_section("existing_memories", _related_block(related), untrusted=True),
            render_turn(turn, self.max_chars),
        ])
        text, secs = timed(self.engine, system or self.system, prompt, self.max_tokens)
        return parse_memories(text, [m["id"] for m in related], self.max_memories), secs


# -- sinks ---------------------------------------------------------------------------------

class MemorySink:
    """blast long-term memory. Ids are derived from the turn, so handling the same turn
    again (a crash before the cursor moved, a replay) rewrites nothing."""

    name = "ltm"

    def __init__(self, home: Union[str, Path], embedder: Any = None, author: str = "curator"):
        self.home = Path(home)
        self.embedder = embedder
        self.author = author
        self._engines: Dict[str, Any] = {}

    def engine(self, project: Optional[str]):
        from ..core import BlastEngine
        key = project or ""
        if key not in self._engines:
            try:
                eng = BlastEngine(str(self.home), embedder=self.embedder, project=key)
            except ValueError:  # unknown project: still write, unscoped
                log.warning("pipeline: project %r is not registered in %s; writing unscoped", project, self.home)
                eng = self._engines.get("") or BlastEngine(str(self.home), embedder=self.embedder, project="")
            self._engines[key] = eng
        return self._engines[key]

    def _records(self, turn: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
        """Every memory in the store by id, retired ones included."""
        return self.engine(turn.get("project"))._get_fold_cache()["memories"]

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

    def written_before(self, turn: Dict[str, Any], ids: Sequence[str], ts: float) -> List[str]:
        """Those of ``ids`` recorded before ``ts``. (Query results carry no timestamp: the records do.)"""
        records = self._records(turn)
        return [i for i in ids if i in records and records[i].get("timestamp", ts) < ts]

    def related(self, turn: Dict[str, Any], k: int = 5) -> List[Dict[str, Any]]:
        eng = self.engine(turn.get("project"))
        query = "\n".join(x for x in ((turn.get("user") or "")[:1500], (turn.get("transcript") or "")[-1500:]) if x)
        if not query.strip():
            return []
        repos = eng.project.repos if eng.project else None
        return eng.query_memories(query, top_k=k, filter_repo=repos or None)

    def write(self, turn: Dict[str, Any], memories: Sequence[Memory], verdict: Optional[Verdict] = None,
              ref: Optional[int] = None) -> List[Dict[str, Any]]:
        from ..core import BlastEngine, SupersedeError
        eng = self.engine(turn.get("project"))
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
        eng, records = self.engine(turn.get("project")), self._records(turn)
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
        from ..core import BlastEngine
        project = turn.get("project") or ""
        if project not in self._engines:
            try:
                eng = BlastEngine(str(self.home), embedder=self.embedder, project=project)
            except ValueError:
                log.warning("pipeline dry-run: project %r is not registered in %s; querying unscoped",
                            project, self.home)
                eng = BlastEngine(str(self.home), embedder=self.embedder, project="")
            self._engines[project] = eng
        eng = self._engines[project]
        query = "\n".join(x for x in ((turn.get("user") or "")[:1500], (turn.get("transcript") or "")[-1500:]) if x)
        if not query.strip():
            return []
        repos = eng.project.repos if eng.project else None
        return eng.query_memories(query, top_k=k, filter_repo=repos or None)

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
                       **({"source": source} if source else {}), **m.to_dict()}
                new = rec["id"] not in have
                if new:
                    f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                out.append({**rec, "created": new})
        return out


__all__ = ["CATEGORIES", "Gate", "JsonlSink", "Memory", "MemorySink", "Verdict", "Writer", "parse_memories",
           "parse_verdict", "render_turn"]
