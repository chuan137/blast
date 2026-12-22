"""Turn assembly: model calls in, agent turns out.

An agent turn is everything between the user's message and the agent's final reply: one
model call per step of its tool loop. Each request carries the whole conversation, so
the assembler takes only the new messages (the user's message, tool results) from each request, plus the reply
(text, tool calls). When a reply ends the turn (``end_turn``, ``max_tokens``, ...) the
steps are condensed into one ``Turn``: the unit the pipeline judges.

Each conversation keeps its **main line**: the message hashes of its last request. A request
that extends it brings new messages; one that is a shorter prefix of it is an older request
logged late (ignored); a new prompt answered in one call is held, because Claude Code's side
calls (suggestion mode, recap) fork the main line exactly like that: if the next request goes
on from the main line before it, it was a side call and never becomes a turn.

With ``hold_turns`` (Claude Code) every finished turn is held the same way until the main line's
next request: a blocking Stop hook makes the agent go on after ``end_turn``, and a request whose
only new message is the hook's feedback reopens the turn instead of starting one.

A turn the user interrupts (a new prompt while a call was in flight, its reply never captured)
is closed as incomplete when the prompt arrives; ``take_interrupted`` hands such turns over.

A conversation is (session, first message): the agent's main loop and each subagent are
separate conversations (a threaded request stays in the conversation of the reply it follows,
and a ``thread: create`` that branches off its conversation's main line is a forked subagent,
which gets a conversation of its own); requests without tools (title generation, quota checks) are
skipped unless ``require_tools=False``.

A threaded request (Claude Code's ``thread: continue``) sends only its new messages and no
tools, naming the reply it follows by ``previous_message_id``; the assembler rebuilds it from
that reply's request, so it is judged like a request that resends the whole conversation. One
whose reply is unknown (the proxy restarted mid-session) is flagged ``orphan``.
"""
from __future__ import annotations

import hashlib
import re
import time
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from .apis import Message, Part, Response
from .textstream import assignment_text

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
_ELEMENTS = re.compile(r"(?:\s*<([A-Za-z][\w-]*)(?:\s[^>]*)?>.*?</\1>)+\s*", re.S)
_COMMAND_NAME = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
SIDE_CALL_PREFIXES = ("[SUGGESTION MODE", "The user stepped away")
MID_TURN = "The user sent a new message while you were working"
SKILL_BODY = "Base directory for this skill"
STOP_HOOK = "Stop hook feedback:"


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
    context_chars: int = 0
    ended: Optional[float] = None  # when the reply finished; None without a real time (``at`` is then the clock's)
    entrypoint: str = ""


@dataclass
class _Conversation:
    key: str
    session_id: str
    provider: str = ""
    main: List[str] = field(default_factory=list)  # message hashes of the main line's last request
    turns: int = 0
    steps: List[Step] = field(default_factory=list)
    last: float = 0.0
    held: Optional["_Held"] = None


@dataclass
class _Held:
    """A finished turn kept until the next request shows what it was: a one-step turn may be a
    side call (``side``: its exchange is held too), and any turn may go on after a Stop hook."""
    turn: "Turn"
    steps: List[Step]
    exchange: Optional[Dict[str, Any]]
    hashes: List[str]
    main_before: List[str]
    turns_before: int
    at: float
    side: bool = True


@dataclass
class _Thread:
    """A reply a threaded request can follow: its request's messages (rebuilt), and the reply."""
    messages: List[Message]
    has_tools: bool
    reply: Message
    key: str  # its conversation


def reply_message(r: Response) -> Message:
    """The reply as the assistant message a later request would resend."""
    parts = [Part("text", r.text)] if r.text else []
    return Message("assistant", parts + list(r.tool_uses))


@dataclass
class Turn:
    turn_id: str
    session_id: str
    conversation: str
    provider: str
    model: Optional[str]
    started: float
    ended: Optional[float]
    steps: int
    stop_reason: Optional[str]
    incomplete: bool
    user: str
    transcript: str
    tools: Dict[str, int]
    tool_errors: int
    usage: Dict[str, int]
    errors: List[str]
    context_chars: int = 0  # harness text (environment, hooks, reminders, skill bodies) left out of user
    entrypoint: str = ""  # how the CLI was started, when its requests say

    def to_dict(self) -> Dict[str, Any]:
        return dict(self.__dict__)


def _tags_only(text: str) -> bool:
    """A block that is nothing but ``<tag>...</tag>`` elements: the harness's (reminders, command
    echoes, hook output), never typed ("<div> is broken" is not one)."""
    return bool(_ELEMENTS.fullmatch(text))


def _command(text: str) -> Optional[str]:
    """``/name args`` of a slash-command block (``<command-name>`` + ``<command-args>``)."""
    name = _COMMAND_NAME.search(text)
    if not name:
        return None
    args = _COMMAND_ARGS.search(text)
    return " ".join(x for x in (name.group(1).strip(), args.group(1).strip() if args else "") if x)


def user_texts(m: Message) -> "tuple[List[str], int]":
    """What the user wrote in a message, by block structure: (texts, chars of harness text left out).

    ``role: system`` messages (environment, SessionStart hook output, harness notes) and blocks
    made only of tags are harness text; a slash command counts as ``/name args`` and the expanded
    body after it does not; a local command (after a ``<local-command-caveat>``, or followed by its
    ``<local-command-stdout>``) is not the user's prompt at all;
    text next to tool results is the harness's ("Tool loaded.") except a mid-turn message, which
    is unwrapped. Injected skill bodies are left out by their header (a backstop), and so is a
    Stop hook's feedback (``render_new`` shows it as the hook's)."""
    texts = [p.text for p in m.parts if p.kind == "text"]
    if m.role == "system":
        return [], sum(len(t) for t in texts)
    beside_results = any(p.kind == "tool_result" for p in m.parts)
    out: List[str] = []
    context = 0
    local = expanded = False
    for i, t in enumerate(texts):
        if t.lstrip().startswith(STOP_HOOK):
            context += len(t)
            continue
        if t.lstrip().startswith(MID_TURN):
            out.append(t.lstrip()[len(MID_TURN):].lstrip(" :\n"))
            context += len(MID_TURN)
            continue
        assignment = assignment_text(clean(t))  # reminders may share its block
        if assignment is not None:
            out.append(assignment)
            context += max(0, len(t) - len(assignment))
            continue
        if _tags_only(t.strip()):
            cmd = _command(t)
            local = local or (i + 1 < len(texts) and "<local-command-stdout>" in texts[i + 1])
            if cmd and not local:
                out.append(cmd)
                expanded = True
            local = "<local-command-caveat>" in t
            context += len(t) if not cmd or local else 0
            continue
        if expanded or beside_results or t.lstrip().startswith(SKILL_BODY):
            context += len(t)
            continue
        c = clean(t)
        context += len(t) - len(c)
        if c:
            out.append(c)
    return out, context


def render_new(messages: List[Message]) -> "tuple[List[str], str, int, int]":
    """Transcript lines for the new (non-assistant) messages of a request:
    (lines, the user's own text, tool results reporting errors, chars of harness text left out)."""
    lines: List[str] = []
    user: List[str] = []
    errors = context = 0
    for m in messages:
        texts, dropped = user_texts(m)
        context += dropped
        for t in texts:
            user.append(t)
            lines.append(f"USER: {clip(t, USER_CHARS)}")
        if m.role == "user":
            lines += [f"HOOK: {clip(clean(p.text.lstrip()[len(STOP_HOOK):]), USER_CHARS)}" for p in m.parts
                      if p.kind == "text" and p.text.lstrip().startswith(STOP_HOOK)]
        for p in m.parts:
            if p.kind == "tool_result":
                errors += p.is_error
                tag = "TOOL_RESULT (error)" if p.is_error else "TOOL_RESULT"
                lines.append(f"{tag}: {clip(clean(p.text), TOOL_RESULT_CHARS)}")
            elif p.kind in ("image", "document"):
                lines.append(f"USER: [{p.kind}]")
    return lines, "\n\n".join(user), errors, context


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


def message_hash(m: Message) -> str:
    """Identity of a message across requests (cache markers and thinking blocks do not count)."""
    h = hashlib.sha1(m.role.encode())
    for p in m.parts:
        h.update(f"\0{p.kind}\0{p.name or ''}\0{int(bool(p.is_error))}\0".encode())
        h.update(p.text.encode("utf-8", "replace"))
    return h.hexdigest()[:16]


def _common(a: List[str], b: List[str]) -> int:
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n


def _new_messages(messages: List[Message], hashes: List[str], main: Optional[List[str]]) -> List[Message]:
    """Messages added since the main line's last request (assistant ones included). For a
    conversation seen for the first time, or a request that leaves the main line (a rewind),
    only what follows the last assistant message: old history is not a new turn."""
    if main is not None and _common(hashes, main) == len(main):
        return messages[len(main):]  # the same messages again (a retry): nothing new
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


def _hook_continuation(new: List[Message]) -> bool:
    """The request's new messages are only a Stop hook's feedback (and harness notes): the agent
    goes on with the turn the hook would not let it end."""
    users = [m for m in new if m.role == "user"]
    return bool(users) and all(_typed(m) and all(p.text.lstrip().startswith(STOP_HOOK)
                                                 for p in m.parts if p.kind == "text") for m in users)


def _side_call_text(text: str) -> bool:
    """Backstop for a held turn that no later request resolves: Claude Code's side-call prompts."""
    return text.lstrip().startswith(SIDE_CALL_PREFIXES)


def conversation_key(session_id: str, messages: List[Message]) -> str:
    first = next((m for m in messages if m.role == "user"), None)
    seed = ""
    if first is not None:
        seed = "\n".join(clean(p.text) for p in first.parts if p.kind in ("text", "tool_result"))[:1000]
    return f"{session_id}:{hashlib.sha1(seed.encode('utf-8', 'replace')).hexdigest()[:10]}"


class TurnAssembler:
    """Not thread-safe: the caller serializes ``add`` / ``flush_*`` / ``take_ready``.

    Everything to publish is queued, in order, for ``take_ready``: ``("exchange", data)`` per model
    call given an ``exchange`` (with its ``kind``: main, side_call, stale, no_tools) and
    ``("turn", Turn)``. ``add`` and ``flush_*`` also return the turns they finish.
    """

    def __init__(self, require_tools: bool = True, max_conversations: int = 256, cache_mark: bool = True,
                 max_threads: int = 64, hold_turns: bool = False):
        self.require_tools = require_tools
        self.cache_mark = cache_mark  # Claude Code: a request without a cache mark is a side call
        self.hold_turns = hold_turns  # Claude Code: a finished turn waits for the next request (Stop hooks)
        self.max_conversations = max_conversations
        self.max_threads = max_threads
        self._convs: Dict[str, _Conversation] = {}
        self._threads: "OrderedDict[str, _Thread]" = OrderedDict()  # reply id -> what it answered
        self._ready: List[tuple] = []

    def take_ready(self) -> List[tuple]:
        ready, self._ready = self._ready, []
        return ready

    def _exchange(self, exchange: Optional[Dict[str, Any]], kind: str) -> None:
        if exchange is not None:
            self._ready.append(("exchange", dict(exchange, kind=kind)))

    def _emit(self, turn: Turn) -> Turn:
        self._ready.append(("turn", turn))
        return turn

    def add(self, session_id: str, provider: str, messages: List[Message], has_tools: bool,
            reply: Response, status: int = 200, at: Optional[float] = None,
            exchange: Optional[Dict[str, Any]] = None, thread: Optional[Dict[str, Any]] = None, entrypoint: str = "") -> Optional[Turn]:
        """Record one model call; the ``Turn`` this call finished, if any (an interrupted turn it
        closed goes only to ``take_ready``). ``thread`` is the request's ``thread`` field, if any."""
        if isinstance(thread, dict) and thread.get("type") == "continue":
            prev = self._threads.get(thread.get("previous_message_id") or "")
            if prev is None:
                self._exchange(exchange, "orphan")
                return None
            messages = prev.messages + [prev.reply] + messages
            has_tools = prev.has_tools
            key = prev.key
        else:
            key = conversation_key(session_id, messages)
            parent = self._convs.get(key)
            if isinstance(thread, dict) and thread.get("type") == "create" and parent is not None \
                    and _common([message_hash(m) for m in messages], parent.main) < len(parent.main):
                # A forked subagent resends its parent's conversation up to the call that forked it,
                # where the parent has gone on: it branches off the main line. Claude Code's other
                # creates (a new prompt, a retry after a 404) extend it. The fork's steps must not
                # join the parent's turns.
                key = f"{key}+{reply.message_id or len(self._convs)}"
        if reply.message_id and messages:
            self._threads[reply.message_id] = _Thread(messages, has_tools, reply_message(reply), key)
            while len(self._threads) > self.max_threads:
                self._threads.popitem(last=False)
        return self._add(key, session_id, provider, messages, has_tools, reply, status, at, exchange, entrypoint)

    def _add(self, key: str, session_id: str, provider: str, messages: List[Message], has_tools: bool,
             reply: Response, status: int, at: Optional[float],
             exchange: Optional[Dict[str, Any]], entrypoint: str = "") -> Optional[Turn]:
        if not messages or (self.require_tools and not has_tools):
            self._exchange(exchange, "no_tools")
            return None
        ended, at = at, time.time() if at is None else at
        conv = self._convs.get(key)
        hashes = [message_hash(m) for m in messages]
        done: Optional[Turn] = None
        if conv is not None and conv.held is not None and conv.held.side:
            done = self._resolve(conv, hashes)
        if self.cache_mark and provider == "anthropic" and not messages[-1].cached:
            # Claude Code marks the last message of every main-loop request for caching; its side
            # calls (suggestion, recap) fork the main request without the mark. A side call can
            # confirm a held turn it goes on from (above), but never starts, joins or moves one.
            self._exchange(exchange, "side_call")
            return done
        if conv is not None and len(hashes) < len(conv.main) and _common(hashes, conv.main) == len(hashes):
            self._exchange(exchange, "stale")  # an older request of the main line, logged late
            return done
        tail, new = _split_interrupted(_new_messages(messages, hashes, conv.main if conv else None))
        if conv is not None and conv.steps and tail is not None:
            self._interrupt(conv, tail)
        if conv is not None and conv.held is not None:
            if _hook_continuation(new):  # the turn goes on: its steps are open again
                h, conv.held = conv.held, None
                conv.steps, conv.turns = h.steps, h.turns_before
            else:
                done = self._emit(conv.held.turn)
                conv.held = None
        if conv is None:
            conv = self._convs[key] = _Conversation(key=key, session_id=session_id)
            self._prune()
        fresh = not conv.steps
        main_before, turns_before = conv.main, conv.turns
        conv.main = hashes
        conv.last = at
        conv.provider = provider

        lines, user_text, tool_errors, context = render_new(new)
        reply_lines, tools = render_reply(reply)
        err = reply.error or (f"HTTP {status}" if status >= 400 else None)
        if status >= 400 and not reply.error:
            reply_lines.append(f"API_ERROR: HTTP {status}")
        conv.steps.append(Step(lines + reply_lines, user_text, tools, tool_errors, reply.stop_reason,
                               reply.model, dict(reply.usage), err, at, context, ended, entrypoint))
        if not (status < 400 and reply.ends_turn):
            self._exchange(exchange, "main")
            return done
        steps = conv.steps
        turn = self._close(conv, incomplete=False)
        if fresh and any(_typed(m) for m in new):
            # A new prompt answered in one call: Claude Code's side calls (suggestion mode, recap)
            # look exactly like this; only the next request tells them apart.
            conv.held = _Held(turn, steps, exchange, hashes, main_before, turns_before, at)
            return done
        self._exchange(exchange, "main")
        if self.hold_turns:
            conv.held = _Held(turn, steps, None, hashes, main_before, turns_before, at, side=False)
            return done
        return self._emit(turn)

    def _resolve(self, conv: _Conversation, hashes: List[str]) -> Optional[Turn]:
        """The next request arrived: a held turn is real if it goes on from it, a side call if it
        goes on from the main line before it."""
        h, conv.held = conv.held, None
        if _common(hashes, h.hashes) < len(h.hashes) and _common(hashes, h.main_before) == len(h.main_before) \
                and h.main_before:
            self._exchange(h.exchange, "side_call")
            conv.main, conv.turns = h.main_before, h.turns_before
            return None
        self._exchange(h.exchange, "main")
        if self.hold_turns:  # a real turn, which a Stop hook may still continue
            h.side, h.exchange = False, None
            conv.held = h
            return None
        return self._emit(h.turn)

    def _settle(self, conv: _Conversation) -> Optional[Turn]:
        """No request will resolve a held turn (idle, closing): fall back to its text."""
        h, conv.held = conv.held, None
        if h.side and _side_call_text(h.turn.user):
            self._exchange(h.exchange, "side_call")
            conv.main, conv.turns = h.main_before, h.turns_before
            return None
        self._exchange(h.exchange, "main")
        return self._emit(h.turn)

    def _interrupt(self, conv: _Conversation, tail: List[Message]) -> None:
        lines, user_text, tool_errors, context = render_new(tail)
        if lines:  # the results of the last step's tool calls: the agent's work, keep it
            conv.steps.append(Step(lines, user_text, [], tool_errors, None, None, {}, None, conv.last, context,
                                   conv.steps[-1].ended))
        self._emit(self._close(conv, incomplete=True))

    def flush_idle(self, idle_secs: float, now: Optional[float] = None) -> List[Turn]:
        """Turns whose agent went quiet mid-loop (crash, interrupt): closed as incomplete; held
        turns no request resolved: settled."""
        now = time.time() if now is None else now
        out: List[Turn] = []
        for c in list(self._convs.values()):
            if c.held is not None and now - c.held.at >= idle_secs:
                t = self._settle(c)
                out += [t] if t else []
            if c.steps and now - c.last >= idle_secs:
                out.append(self._emit(self._close(c, incomplete=True)))
        return out

    def flush_all(self) -> List[Turn]:
        out: List[Turn] = []
        for c in list(self._convs.values()):
            if c.held is not None:
                t = self._settle(c)
                out += [t] if t else []
            if c.steps:
                out.append(self._emit(self._close(c, incomplete=True)))
        return out

    def _prune(self) -> None:
        if len(self._convs) <= self.max_conversations:
            return
        idle = sorted((c for c in self._convs.values() if not c.steps and c.held is None), key=lambda c: c.last)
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
            ended=steps[-1].ended,
            steps=len(steps),
            stop_reason=steps[-1].stop_reason,
            incomplete=incomplete,
            user=clip(user, USER_CHARS),
            transcript=transcript,
            tools=dict(Counter(t for s in steps for t in s.tools)),
            tool_errors=sum(s.tool_errors for s in steps),
            usage=dict(usage),
            errors=[s.error for s in steps if s.error][:5],
            context_chars=sum(s.context_chars for s in steps),
            entrypoint=next((s.entrypoint for s in reversed(steps) if s.entrypoint), ""),
        )


__all__ = ["SIDE_CALL_PREFIXES", "Turn", "TurnAssembler", "clean", "clip", "conversation_key", "message_hash"]
