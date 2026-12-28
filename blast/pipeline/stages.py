"""The two stages of the ltm pipeline.

    Gate      light model, yes/no: is anything in this turn worth remembering?
    Writer    real model, only for a yes: the memories themselves (JSON), checked against
              the existing memories closest to the turn
    sinks.py  where the memories go: StagingSink (default), MemorySink and JsonlSink, importable from here

The prompts and the output form come from the ltm skill (skill.py) unless given per call or instance.
A model's answer is first tidied here (bare forms, case, whitespace, duplicates, lengths), then
checked against the form (form.py).
"""
from __future__ import annotations

import logging
import re
import time
from dataclasses import asdict, dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..core.common import xml_section
from ..memory import (
    CATEGORIES,
    MAX_SUMMARY_CHARS,
    Memory,
    format_memory_bullets as _related_block,
)
from ..extract.turns import clip
from .engines import EngineError, LLMEngine, parse_json, timed
from .form import PipelineForm
from .sinks import JsonlSink, MemorySink, StagingSink, _visible, redact_memory, staging_candidate
from .skill import GATE_FORM, load_skill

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
    values, _ = GATE_FORM.check_output({"verdict": "keep" if keep else "drop", "reason": reason}, {})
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


__all__ = ["CATEGORIES", "Gate", "JsonlSink", "Memory", "MemorySink", "StagingSink", "Verdict", "Writer", "parse_memories",
           "parse_verdict", "redact_memory", "render_turn", "staging_candidate"]
