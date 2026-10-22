"""Turn assembly: model calls in, agent turns out.

An agent turn is everything between the user's message and the agent's final reply: one
model call per step of its tool loop. Each request carries the whole conversation, so
the assembler keeps, per conversation, how many messages it has already seen and takes
only the new ones (the user's message, tool results) from each request, plus the reply
(text, tool calls). When a reply ends the turn (``end_turn``, ``max_tokens``, ...) the
steps are condensed into one ``Turn``: the unit the pipeline judges.

A turn the user interrupts (a new prompt while a call was in flight, its reply never captured)
is closed as incomplete when the prompt arrives; ``take_interrupted`` hands such turns over.

A conversation is (session, first message): the agent's main loop and each subagent are
separate conversations; requests without tools (title generation, quota checks) are
skipped unless ``require_tools=False``.
"""
from __future__ import annotations

import hashlib
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .apis import Message, Part, Response

# Size limits for the condensed transcript (characters).
USER_CHARS = 4000
ASSISTANT_CHARS = 4000
TOOL_INPUT_CHARS = 400
TOOL_RESULT_CHARS = 1200
TRANSCRIPT_CHARS = 30000
TRANSCRIPT_HEAD = 10000

_NOISE = re.compile(r"<(system-reminder|local-command-stdout|command-name|command-message|command-args)>"
                    r".*?</\1>", re.S)
_BLANKS = re.compile(r"\n{3,}")


def clean(text: str) -> str:
    """Drop harness-injected blocks (``<system-reminder>``, slash-command echoes)."""
    return _BLANKS.sub("\n\n", _NOISE.sub("", text or "")).strip()


def clip(text: str, limit: int) -> str:
    """At most ``limit`` chars: the head and the tail, the middle replaced by a marker."""
    if len(text) <= limit:
        return text
    head = limit * 2 // 3
    tail = limit - head
    return f"{text[:head]}\n[... {len(text) - limit} chars omitted ...]\n{text[-tail:]}"


def _one_line(text: str) -> str:
    return " ".join(text.split())


@dataclass
class Step:
    """One model call inside a turn, already condensed."""
    lines: List[str]
    user_text: str
    tools: List[str]
    tool_errors: int
    stop_reason: Optional[str]
    model: Optional[str]
    usage: Dict[str, int]
    error: Optional[str]
    at: float


@dataclass
class _Conversation:
    key: str
    session_id: str
    provider: str = ""
    seen: int = 0
    turns: int = 0
    steps: List[Step] = field(default_factory=list)
    last: float = 0.0


@dataclass
class Turn:
    turn_id: str
    session_id: str
    conversation: str
    provider: str
    model: Optional[str]
    started: float
    ended: float
    steps: int
    stop_reason: Optional[str]
    incomplete: bool
    user: str
    transcript: str
    tools: Dict[str, int]
    tool_errors: int
    usage: Dict[str, int]
    errors: List[str]

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


def render_new(messages: List[Message]) -> "tuple[List[str], str, int]":
    """Transcript lines for the new (non-assistant) messages of a request:
    (lines, the user's own text, tool results reporting errors)."""
    lines: List[str] = []
    user: List[str] = []
    errors = 0
    for m in messages:
        for p in m.parts:
            if p.kind == "text":
                t = clean(p.text)
                if t:
                    user.append(t)
                    lines.append(f"USER: {clip(t, USER_CHARS)}")
            elif p.kind == "tool_result":
                errors += p.is_error
                tag = "TOOL_RESULT (error)" if p.is_error else "TOOL_RESULT"
                lines.append(f"{tag}: {clip(clean(p.text), TOOL_RESULT_CHARS)}")
            elif p.kind in ("image", "document"):
                lines.append(f"USER: [{p.kind}]")
    return lines, "\n\n".join(user), errors


def render_reply(r: Response) -> "tuple[List[str], List[str]]":
    """Transcript lines for a reply, and the names of the tools it called."""
    lines: List[str] = []
    if r.text.strip():
        lines.append(f"ASSISTANT: {clip(r.text.strip(), ASSISTANT_CHARS)}")
    names = []
    for tu in r.tool_uses:
        names.append(tu.name or "?")
        lines.append(f"TOOL_CALL {tu.name}: {clip(_one_line(tu.text), TOOL_INPUT_CHARS)}")
    if r.error:
        lines.append(f"API_ERROR: {clip(r.error, 500)}")
    return lines, names


def _new_messages(messages: List[Message], seen: Optional[int]) -> List[Message]:
    """Messages added since the last request of this conversation (assistant ones included). For a
    conversation seen for the first time (or rewound), only what follows the last assistant
    message: a resumed session's whole history is not a new turn."""
    if seen is not None and len(messages) >= seen:
        return messages[seen:]  # equal length: the same request again (a retry), nothing new
    last_assistant = max((i for i, m in enumerate(messages) if m.role == "assistant"), default=-1)
    return messages[last_assistant + 1:]


def _typed(m: Message) -> bool:
    """A user message the user typed: text, no tool results (text next to tool results is the
    harness's, e.g. "Tool loaded.")."""
    return m.role == "user" and any(p.kind == "text" for p in m.parts) and not any(
        p.kind == "tool_result" for p in m.parts)


def _split_interrupted(new: List[Message]) -> "tuple[Optional[List[Message]], List[Message]]":
    """(what still belongs to the previous turn, or None; what is this request's). An assistant
    message among the new ones is a reply we never captured (the user interrupted the call);
    when a typed prompt follows it, the turn before it ended there."""
    cut = max((i for i, m in enumerate(new) if m.role == "assistant"
               and any(_typed(n) for n in new[i + 1:])), default=-1)
    if cut < 0:
        return None, [m for m in new if m.role != "assistant"]
    return ([m for m in new[:cut] if m.role != "assistant"],
            [m for m in new[cut + 1:] if m.role != "assistant"])


def conversation_key(session_id: str, messages: List[Message]) -> str:
    first = next((m for m in messages if m.role == "user"), None)
    seed = ""
    if first is not None:
        seed = "\n".join(clean(p.text) for p in first.parts if p.kind in ("text", "tool_result"))[:1000]
    return f"{session_id}:{hashlib.sha1(seed.encode('utf-8', 'replace')).hexdigest()[:10]}"


class TurnAssembler:
    """Not thread-safe: the caller serializes ``add`` / ``flush_*``."""

    def __init__(self, require_tools: bool = True, max_conversations: int = 256):
        self.require_tools = require_tools
        self.max_conversations = max_conversations
        self._convs: Dict[str, _Conversation] = {}
        self._interrupted: List[Turn] = []

    def add(self, session_id: str, provider: str, messages: List[Message], has_tools: bool,
            reply: Response, status: int = 200, at: Optional[float] = None) -> Optional[Turn]:
        """Record one model call; the finished ``Turn`` when this reply ended it."""
        if not messages or (self.require_tools and not has_tools):
            return None
        at = time.time() if at is None else at
        key = conversation_key(session_id, messages)
        conv = self._convs.get(key)
        tail, new = _split_interrupted(_new_messages(messages, conv.seen if conv else None))
        if conv is not None and conv.steps and tail is not None:
            self._interrupt(conv, tail)
        if conv is None:
            conv = self._convs[key] = _Conversation(key=key, session_id=session_id)
            self._prune()
        conv.seen = len(messages)
        conv.last = at
        conv.provider = provider

        lines, user_text, tool_errors = render_new(new)
        reply_lines, tools = render_reply(reply)
        err = reply.error or (f"HTTP {status}" if status >= 400 else None)
        if status >= 400 and not reply.error:
            reply_lines.append(f"API_ERROR: HTTP {status}")
        conv.steps.append(Step(lines + reply_lines, user_text, tools, tool_errors, reply.stop_reason,
                               reply.model, dict(reply.usage), err, at))
        if status < 400 and reply.ends_turn:
            return self._close(conv, incomplete=False)
        return None

    def take_interrupted(self) -> List[Turn]:
        """Turns closed (incomplete) because the user's next prompt arrived before their last reply."""
        turns, self._interrupted = self._interrupted, []
        return turns

    def _interrupt(self, conv: _Conversation, tail: List[Message]) -> None:
        lines, user_text, tool_errors = render_new(tail)
        if lines:  # the results of the last step's tool calls: the agent's work, keep it
            conv.steps.append(Step(lines, user_text, [], tool_errors, None, None, {}, None, conv.last))
        self._interrupted.append(self._close(conv, incomplete=True))

    def flush_idle(self, idle_secs: float, now: Optional[float] = None) -> List[Turn]:
        """Turns whose agent went quiet mid-loop (crash, interrupt): closed as incomplete."""
        now = time.time() if now is None else now
        return [self._close(c, incomplete=True)
                for c in list(self._convs.values()) if c.steps and now - c.last >= idle_secs]

    def flush_all(self) -> List[Turn]:
        return [self._close(c, incomplete=True) for c in list(self._convs.values()) if c.steps]

    def _prune(self) -> None:
        if len(self._convs) <= self.max_conversations:
            return
        idle = sorted((c for c in self._convs.values() if not c.steps), key=lambda c: c.last)
        for c in idle[: len(self._convs) - self.max_conversations]:
            del self._convs[c.key]

    def _close(self, conv: _Conversation, incomplete: bool) -> Turn:
        steps, conv.steps = conv.steps, []
        conv.turns += 1
        lines = [line for s in steps for line in s.lines]
        transcript = "\n".join(lines)
        if len(transcript) > TRANSCRIPT_CHARS:
            head = transcript[:TRANSCRIPT_HEAD]
            tail = transcript[-(TRANSCRIPT_CHARS - TRANSCRIPT_HEAD):]
            transcript = f"{head}\n[... {len(transcript) - TRANSCRIPT_CHARS} chars omitted ...]\n{tail}"
        usage: Counter = Counter()
        for s in steps:
            usage.update({"input_tokens": s.usage.get("input_tokens", 0),
                          "output_tokens": s.usage.get("output_tokens", 0)})
        user = next((s.user_text for s in steps if s.user_text), "")
        digest = hashlib.sha1(f"{conv.key}|{conv.turns}|{steps[0].lines[:3]}".encode("utf-8", "replace"))
        return Turn(
            turn_id=f"x_{digest.hexdigest()[:12]}",
            session_id=conv.session_id,
            conversation=conv.key.split(":")[-1],
            provider=conv.provider,
            model=next((s.model for s in reversed(steps) if s.model), None),
            started=steps[0].at,
            ended=steps[-1].at,
            steps=len(steps),
            stop_reason=steps[-1].stop_reason,
            incomplete=incomplete,
            user=clip(user, USER_CHARS),
            transcript=transcript,
            tools=dict(Counter(t for s in steps for t in s.tools)),
            tool_errors=sum(s.tool_errors for s in steps),
            usage=dict(usage),
            errors=[s.error for s in steps if s.error][:5],
        )


__all__ = ["Turn", "TurnAssembler", "clean", "clip", "conversation_key"]
