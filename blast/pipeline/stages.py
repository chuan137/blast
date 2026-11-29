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


class Gate:
    """Stage 1. ``on_error`` decides what a failed gate call means: "drop" (default) or "keep"."""

    def __init__(self, engine: LLMEngine, *, system: Optional[str] = None, max_chars: int = 12000,
                 max_tokens: int = 200, on_error: str = "drop"):
        if on_error not in ("drop", "keep"):
            raise ValueError("on_error must be 'drop' or 'keep'")
        self.engine = engine
        self.system = system or GATE_PROMPT.read_text(encoding="utf-8")
        self.max_chars = max_chars
        self.max_tokens = max_tokens
        self.on_error = on_error

    def __call__(self, turn: Dict[str, Any]) -> Verdict:
        if not (turn.get("user") or "").strip() and not (turn.get("transcript") or "").strip():
            return Verdict(False, "empty turn", "rules")
        t0 = time.perf_counter()
        try:
            text, secs = timed(self.engine, self.system, render_turn(turn, self.max_chars), self.max_tokens)
            keep, reason = parse_verdict(text)
        except (EngineError, ValueError) as e:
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


class Writer:
    """Stage 2. Raises EngineError / ValueError when the model fails or answers garbage."""

    def __init__(self, engine: LLMEngine, *, system: Optional[str] = None, max_chars: int = 30000,
                 max_tokens: int = 1500, max_memories: int = 3):
        self.engine = engine
        self.system = system or WRITER_PROMPT.read_text(encoding="utf-8")
        self.max_chars = max_chars
        self.max_tokens = max_tokens
        self.max_memories = max_memories

    def __call__(self, turn: Dict[str, Any], related: Sequence[Dict[str, Any]],
                 verdict: Optional[Verdict] = None) -> Tuple[List[Memory], float]:
        reason = verdict.reason if verdict else "(no gate)"
        prompt = "\n\n".join([
            xml_section("gate_verdict", reason, untrusted=True),
            xml_section("existing_memories", _related_block(related), untrusted=True),
            render_turn(turn, self.max_chars),
        ])
        text, secs = timed(self.engine, self.system, prompt, self.max_tokens)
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
            out.append({"id": got, "created": bool(getattr(eng, "_last_event_created", True)), **m.to_dict()})
        return out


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

    def write(self, turn: Dict[str, Any], memories: Sequence[Memory], verdict: Optional[Verdict] = None,
              ref: Optional[int] = None) -> List[Dict[str, Any]]:
        from ..core import BlastEngine
        source = memory_source(turn.get("cwd"), observed_at=turn.get("ended"),
                               task=turn.get("task"), item=turn.get("item"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        out = []
        with open(self.path, "a", encoding="utf-8") as f:
            for i, m in enumerate(memories):
                rec = {"id": BlastEngine.deterministic_learning_id(f"pipeline:{turn['turn_id']}", i),
                       "turn_id": turn["turn_id"], "project": turn.get("project"),
                       **({"source": source} if source else {}), **m.to_dict()}
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                out.append({**rec, "created": True})
        return out


__all__ = ["CATEGORIES", "Gate", "JsonlSink", "Memory", "MemorySink", "Verdict", "Writer", "parse_memories",
           "parse_verdict", "render_turn"]
