"""Native capture: ``turn.extracted`` turns and usage records from an agent's own output, without the
proxy (docs/design/agent-runtime.md, "Process and event contracts").

    ClaudeStream       ``claude -p --output-format stream-json`` lines
    CodexStream        ``codex exec --json`` lines
    ClaudeTranscript   records of a session transcript (read by ``blast.extract.interactive``)
    CodexRollout       records of a Codex rollout file (read by ``blast.extract.scan``)

An adapter is fed one line (or record) at a time and keeps only redacted, clipped text. ``turns()``
returns the turns so far, ``usage()`` the usage records. Identity (run, project, cwd, task, item) is
the host's (``Identity``); nothing the agent writes can change it. Feeding the same input to a new
adapter gives the same ``turn_id``s. With ``reports``, the body of each ``bb report`` call that succeeded
is part of its turn's transcript; the transcript scan sets it for board runs only. With ``scan`` (the transcript
scan only), a background task notice is not taken for something the user said, and a background launch's receipt is
not taken for the subagent's report, and a slash command the CLI records or a timer's /loop resend is not taken for
something the user just said. Nothing here publishes on its own. The runner uses it only with
``BLAST_CAPTURE=native`` (``blast.agents.collect``).
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import shlex
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from .textstream import (CMD, ERROR_CLIP, HANDBACK, INTERRUPT, REPORT_CLIP, SPAWN, _blocks, _failed_call, _handback_text,
                         _redact, _report,
                         _strip_reminders, assignment_text, has_credential)
from .turns import ASSISTANT_CHARS, TRANSCRIPT_CHARS, USER_CHARS, clip

log = logging.getLogger("blast.extract.native")

EXTRACTOR = "native"
MAIN = ""  # the conversation key of the main line; a subagent's is its agent / parent tool id
REPORT_BODY_CLIP = 6000  # chars of one ``bb report`` body kept
NOTICE_LABEL = "[BACKGROUND TASK NOTICE: written by the CLI when a background task reported, not something the user said]"
TIMER_LABEL = "[SCHEDULED PROMPT: a command re-sent by a timer, not something the user just said]"
REPORT_LABEL = "[AGENT REPORT: the agent's own report to the board, not something the user said]"
BOARD_TOOLS = ("mcp__blast__board", "mcp:blast.board")  # Claude Code's and Codex's name for the board tool
SHELL_TOOLS = ("Bash", "shell")
_REPORT_FLAGS = ("--summary", "--point", "--field", "--form-json", "--blocked")
# The command itself, at the start (after a ``cd`` only): a mention of it inside another command is not a report.
_SHELL_REPORT = re.compile(r"\s*(?:cd [^\n;&|]+(?:&&|;)\s*)?(?:uv run )?(?:[\w./-]*/)?blast bb report(?![\w-])")
_HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)(\w+)\1")
TOKEN_FIELDS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
_ID = re.compile(r"[\w.:-]{1,128}")


def _id(value: Any) -> str:
    """An identifier from the agent's output, '' when it does not look like one."""
    return value if isinstance(value, str) and _ID.fullmatch(value) else ""


def _prompt(prompt: str) -> str:
    """The prompt the host started a run with, read the way a user message is: an assignment's input prompt."""
    asked = assignment_text(_strip_reminders(prompt or "").strip())
    return _text(prompt if asked is None else asked, USER_CHARS)


def _count(value: Any) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _text(value: Any, limit: int) -> str:
    """Untrusted text as it may be stored: redacted first, then clipped (a cut secret would not match)."""
    return clip(_redact(str(value or "").strip()), limit)


def _secret(*values: Any) -> bool:
    """Whether any of the raw values holds a credential. Asked before clipping, which can cut it out."""
    return any(has_credential(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)) for v in values if v)


def _raw(content: Any) -> str:
    """The whole text of a tool result or message content, unclipped."""
    if isinstance(content, str):
        return content
    return " ".join(x if isinstance(x, str) else str(x.get("text") or "") if isinstance(x, dict) else ""
                    for x in content or [])


def _flag_values(args: List[str]) -> List[str]:
    """The text a report passes as arguments rather than in its document."""
    out = []
    for i, arg in enumerate(args):
        flag, eq, value = arg.partition("=")
        if flag in _REPORT_FLAGS:
            out.append(value if eq else args[i + 1] if i + 1 < len(args) else "")
    return out


def _shell_report(command: Any) -> str:
    """What a shell command reports to the board; '' when it is not a ``blast bb report``."""
    if isinstance(command, list):  # ["bash", "-lc", script]
        command = command[-1] if len(command) > 2 and command[1] in ("-c", "-lc") else shlex.join(map(str, command))
    command = str(command or "")
    if re.match(r"\S*sh -l?c ", command):
        try:
            command = shlex.split(command)[-1]
        except ValueError:
            return ""
    found = _SHELL_REPORT.match(command)
    if not found:
        return ""
    rest, document = command[found.end():], ""
    head, _, body = rest.partition("\n")
    if here := _HEREDOC.search(head):
        end = re.search(rf"(?m)^\t*{here.group(2)}[ \t]*$", body)
        document, rest = body[:end.start()] if end else body, head[:here.start()]
    try:
        flags = _flag_values(shlex.split(rest))
    except ValueError:
        flags = []
    return "\n".join(filter(None, (*flags, document.strip())))


def _report_body(name: str, args: Any) -> str:
    """The title, points and fields of a ``bb report`` call as the agent wrote them; '' for any other call."""
    if not isinstance(args, dict):
        return ""
    if name in SHELL_TOOLS:
        return _shell_report(args.get("command"))
    argv = args.get("args")
    if name not in BOARD_TOOLS or not isinstance(argv, list) or not argv or argv[0] != "report":
        return ""
    return "\n".join(filter(None, (*_flag_values(list(map(str, argv))), str(args.get("stdin") or "").strip())))


def _notice_body(event: Dict[str, Any], content: Any) -> Optional[str]:
    """The text of a user record the CLI wrote to say a background task reported; None for any other record.
    Marked by ``origin``; a record with neither that mark nor ``promptSource`` is one when it is nothing else."""
    if isinstance(content, list) and any(b.get("type") == "tool_result" for b in content):
        return None
    text = _raw(content).strip()
    origin = event.get("origin")
    if isinstance(origin, dict) and origin.get("kind") == "task-notification":
        return text
    bare = "origin" not in event and "promptSource" not in event
    return text if bare and text.startswith("<task-notification>") and text.endswith("</task-notification>") else None


def _command(event: Dict[str, Any], content: Any) -> Optional[Tuple[str, str]]:
    """For a slash command record whose ``user`` is not ``/name args``: (user, transcript part). None for every
    other record, including one that lacks the fields that tell who sent the command."""
    if not isinstance(content, str) or "promptSource" in event or "attachment" in event:  # a queued prompt
        return None
    text = _strip_reminders(content).strip()
    found = CMD.fullmatch(text)
    if not found:
        return None
    name, args = found.group(1).strip(), (found.group(2) or "").strip()
    origin, turn_origin = event.get("origin"), event.get("turnOrigin")
    message_first = text.startswith("<command-message>")
    if origin is None and turn_origin is None and not message_first:  # built into the CLI: /model, /clear
        return (_text(args, USER_CHARS) if name == "compact" else ""), ""  # only /compact takes the user's words
    if origin is None and turn_origin == "scheduled" and event.get("scheduledFireId") and message_first:
        return "", TIMER_LABEL + "\n" + _text(content, REPORT_CLIP)
    typed = isinstance(origin, dict) and origin.get("kind") == "human" and turn_origin == "human"
    return ("", "") if typed and message_first and not args else None


def _report_part(body: str) -> str:
    body = _redact(body.strip())  # before the cut: a cut secret would not match
    return REPORT_LABEL + "\n" + (body if len(body) <= REPORT_BODY_CLIP else body[:REPORT_BODY_CLIP] + "…")


@dataclass(frozen=True)
class Identity:
    """What the host knows about a run. ``run_id`` must be the same on a replay of the same run."""
    run_id: str
    agent: str = "claude"
    project: str = ""
    cwd: str = ""
    task: Optional[str] = None
    item: Optional[str] = None


@dataclass
class _Turn:
    turn_id: str
    key: str
    user: str
    parent_task: bool
    start: int  # where its first record begins in the source (a transcript offset)
    parts: List[Any] = field(default_factory=list)  # str, or the call dict of a failed call
    tools: Counter = field(default_factory=Counter)
    tool_errors: int = 0
    stop: Optional[str] = None
    model: Optional[str] = None
    context_chars: int = 0
    ended: Optional[float] = None
    started: Optional[float] = None
    message_id: str = ""
    message_ids: set = field(default_factory=set)  # every reply in it: the same on the stream and in the transcript
    entrypoint: str = ""  # how the CLI was started (transcript records say; streams do not)
    prompted: bool = False  # a prompt the CLI marked as one (promptSource) is in it
    credential: bool = False  # something that went into it held a credential
    notices: int = 0  # how many of its parts the CLI wrote unasked: task notices, timer resends


class _Adapter:
    def __init__(self, identity: Identity, *, clock: Callable[[], float] = time.time, reports: bool = False,
                 scan: bool = False) -> None:
        self.reports = reports
        self.scan = scan
        self.identity = identity
        self.clock = clock
        self.session_id = ""
        self.skipped = 0  # lines that were not a usable event
        self._turns: List[_Turn] = []
        self._current: Dict[str, _Turn] = {}
        self._calls: Dict[str, List[Dict[str, Any]]] = {}  # conversation -> its tool calls, in order
        self._byid: Dict[str, Dict[str, Any]] = {}
        self._usage: Dict[str, Dict[str, Any]] = {}
        self._ordinal: Counter = Counter()

    def feed(self, line: str) -> None:
        """One output line; a line that is not an event of the expected shape is counted and skipped."""
        self.feed_at(line, 0)

    def feed_at(self, line: str, start: int) -> None:
        """``feed`` for a line that begins at ``start`` in its source."""
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            self.skipped += 1
            return
        self._accept(event, start)

    def _accept(self, event: Any, start: int) -> None:
        if not isinstance(event, dict):
            self.skipped += 1
            return
        try:
            self._record(event, start)
        except (AttributeError, KeyError, TypeError, ValueError, IndexError, RecursionError) as e:
            self.skipped += 1
            log.warning("native capture: skipped a malformed event (%s)", type(e).__name__)

    def _record(self, event: Dict[str, Any], start: int) -> None:
        raise NotImplementedError

    # -- turns ----------------------------------------------------------------------------

    def _open(self, key: str, user: str, *, anchor: str = "", parent_task: bool = False, start: int = 0) -> _Turn:
        self._ordinal[key] += 1
        # run ids repeat across projects
        anchor = anchor or f"{self.identity.project}|{self.identity.run_id}|{key}|{self._ordinal[key]}"
        digest = hashlib.sha1(f"{self.identity.agent}|{anchor}".encode("utf-8", "replace")).hexdigest()[:12]
        turn = _Turn(turn_id=f"n_{digest}", key=key, user=user, parent_task=parent_task, start=start)
        self._turns.append(turn)
        self._current[key] = turn
        return turn

    def _call(self, turn: _Turn, call_id: str, name: str, args: Any) -> Dict[str, Any]:
        name = _text(name, 80) or "?"
        # Kept as the redacted, clipped JSON the failure context is rendered from.
        safe = {k: _text(v if isinstance(v, str) else json.dumps(v, ensure_ascii=False), 400)
                for k, v in args.items()} if isinstance(args, dict) else {}
        call = {"name": name, "raw": json.dumps(safe, ensure_ascii=False), "err": None, "turn": turn, "output": ""}
        self._calls.setdefault(turn.key, []).append(call)
        if call_id:
            self._byid[call_id] = call
        turn.tools[name] += 1
        return call

    def _fail(self, turn: _Turn, call: Optional[Dict[str, Any]], output: str) -> None:
        turn.tool_errors += 1
        output = _redact(output)
        output = output if len(output) <= ERROR_CLIP else output[:ERROR_CLIP] + "…"
        if call is None:
            turn.parts.append("[ERROR] " + output)
            return
        call.update(err=True, output=output)
        turn.parts.append(call)

    def _part(self, part: Any) -> str:
        if isinstance(part, str):
            return part
        calls = self._calls[part["turn"].key]
        k = next(i for i, c in enumerate(calls) if c is part)
        return _failed_call(calls, k, part["output"])

    def _transcript(self, turn: _Turn) -> str:
        # Notices and timer resends nobody answered leave the turn empty, so that no model is asked about it.
        if turn.notices and not turn.user and not turn.tools and len(turn.parts) == turn.notices:
            return ""
        return clip("\n\n".join(filter(None, map(self._part, turn.parts))), TRANSCRIPT_CHARS)

    def closed(self, turn_id: str) -> bool:
        """Whether a later turn of the same conversation began: nothing more can join this one."""
        return any(t.turn_id == turn_id and self._current.get(t.key) is not t for t in self._turns)

    def starts(self) -> Dict[str, int]:
        return {t.turn_id: t.start for t in self._turns}

    def times(self) -> Dict[str, Optional[float]]:
        """When each turn began; None where the source carries no time."""
        return {t.turn_id: t.started for t in self._turns}

    def message_ids(self) -> Dict[str, set]:
        return {t.turn_id: set(t.message_ids) for t in self._turns}

    def turns(self, *, lossy: bool = False) -> List[Dict[str, Any]]:
        """The turns so far. ``lossy``: the host dropped lines, so none of them is known to be whole."""
        ident = self.identity
        extra = {k: v for k, v in (("task", ident.task), ("item", ident.item)) if v}
        return [{"turn_id": t.turn_id, "session_id": self.session_id, "run_id": ident.run_id, "agent": ident.agent,
                 "project": ident.project, "cwd": ident.cwd, **extra, "ended": t.ended, "model": t.model,
                 "user": t.user, "transcript": self._transcript(t),
                 "tools": dict(t.tools), "tool_errors": t.tool_errors,
                 "incomplete": lossy or t.stop != "end_turn", "parent_task": t.parent_task,
                 "source": "subagent" if t.key != MAIN else "main", "context_chars": t.context_chars,
                 **({"entrypoint": t.entrypoint} if t.entrypoint else {}),
                 **({"credential": True} if t.credential else {}),
                 "extractor": EXTRACTOR} for t in self._turns]

    # -- usage ----------------------------------------------------------------------------

    def _observe(self, event_id: str, model: Optional[str], counts: Dict[str, Optional[int]],
                 estimated: bool, at: Optional[float] = None, **extra: Any) -> None:
        old = self._usage.get(event_id, {})
        estimated = estimated and old.get("estimated", True)
        # a reply's counts only grow: a repeat of its starting count must not undo the final one
        merged = {k: max((v for v in (counts.get(k), old.get(k)) if v is not None), default=None) for k in TOKEN_FIELDS}
        self._usage[event_id] = {
            "event_id": event_id, "project": self.identity.project, "run_id": self.identity.run_id, "session_id": self.session_id,
            "model": model or old.get("model"), "at": old.get("at") or (self.clock() if at is None else at), **merged, **extra,
            "missing": [k for k in TOKEN_FIELDS if merged[k] is None], "estimated": estimated}

    def usage(self) -> List[Dict[str, Any]]:
        """One record per native usage event: counts are per event, never cumulative."""
        return [dict(u) for u in self._usage.values()]


class _ClaudeMessages(_Adapter):
    """The message records Claude Code writes, both on its stream and in its transcripts."""

    def __init__(self, identity: Identity, **kw: Any) -> None:
        super().__init__(identity, **kw)
        self._seen: set = set()  # record uuids: a repeated record adds nothing

    def _message(self, event: Dict[str, Any], key: str, start: int, at: Optional[float]) -> None:
        uid = _id(event.get("uuid"))
        if uid:
            if uid in self._seen:
                return
            self._seen.add(uid)
        message = event["message"]
        if event["type"] == "user":
            # a prompt the CLI itself marks as one (promptSource), whatever its text looks like
            prompted = key == MAIN and "promptSource" in event and not event.get("isMeta")
            body = _notice_body(event, message["content"]) if self.scan else None
            result = event.get("toolUseResult")
            command = _command(event, message["content"]) if self.scan and key == MAIN else None
            if body is not None:
                self._notice(body, key, uid, start, at, prompted=prompted)
            elif command is not None:
                self._commanded(message["content"], *command, key, uid, start, at)
            else:
                launched = self.scan and isinstance(result, dict) and result.get("status") == "async_launched"
                self._user(message, key, uid, start, at, prompted=prompted, launched=launched)
        else:
            self._assistant(message, key, start, at)
        turn = self._current.get(key)
        if turn is not None:
            turn.entrypoint = _id(event.get("entrypoint")) or turn.entrypoint

    def _notice(self, body: str, key: str, uid: str, start: int, at: Optional[float], *, prompted: bool) -> None:
        """A background task notice: a turn with no user message. One the CLI did not mark as a prompt and
        that arrives while the agent is still working joins that turn, which keeps the person's request."""
        part = NOTICE_LABEL + "\n" + _text(body, REPORT_CLIP)
        turn = self._current.get(key)
        if turn is not None and part in turn.parts:  # a queued notice recorded twice
            return
        if prompted or turn is None or turn.stop not in (None, "tool_use"):
            turn = self._open(key, "", anchor=uid, start=start)
            turn.started = turn.ended = at
        turn.parts.append(part)
        turn.notices += 1
        turn.credential |= _secret(body)

    def _commanded(self, content: str, user: str, part: str, key: str, uid: str, start: int,
                   at: Optional[float]) -> None:
        """A turn for a command record. It opens even with no ``user``: its reply is not the previous turn's."""
        turn = self._open(key, user, anchor=uid, start=start)
        turn.started = turn.ended = at
        turn.credential = _secret(content)
        turn.context_chars += max(0, len(content) - len(user))
        if part:
            turn.parts.append(part)
            turn.notices += 1

    def _user(self, message: Dict[str, Any], key: str, uid: str, start: int, at: Optional[float], *,
              prompted: bool = False, launched: bool = False) -> None:
        content = message["content"]
        texts = [content] if isinstance(content, str) else [
            str(b.get("text") or "") for b in content if b.get("type") == "text"]
        if any(INTERRUPT.search(t) for t in texts) and key in self._current:
            self._current[key].stop = "interrupted"
        opened: Optional[_Turn] = None
        context = 0
        # a tool result's block carries a prompt of its own only when the CLI queued one beside it
        prompted = prompted and not (
            isinstance(content, list) and any(b.get("type") == "tool_result" for b in content))
        failed = {b.get("tool_use_id"): _raw(b.get("content")) for b in content
                  if b.get("type") == "tool_result" and b.get("is_error")} if isinstance(content, list) else {}
        for kind, text, call_id, dropped in _blocks({"content": content}):
            context += dropped
            if kind == "user":
                secret = _secret(text)
                text = _text(text, USER_CHARS)
                current = self._current.get(key)
                if opened is not None:
                    opened.user = clip(f"{opened.user}\n\n{text}", USER_CHARS)
                elif (current is not None and current.user == text and not current.parts and not current.tools
                      and not (prompted and current.prompted)):  # a second marked prompt is a new one
                    opened = current  # the host's prompt echoed back, or a queued prompt recorded twice
                else:  # a subagent's first message is the task its parent wrote
                    opened = self._open(key, text, anchor=uid, start=start,
                                        parent_task=key != MAIN and current is None)
                    opened.started = at
                opened.ended = at
                opened.prompted = opened.prompted or prompted
                opened.credential = opened.credential or secret
                continue
            if kind not in ("error", "ok"):
                continue
            call = self._byid.get(call_id or "")
            if call is not None:
                call["err"] = kind == "error"
                body = call.pop("report", "")
                if body and kind == "ok":
                    call["turn"].parts.append(body)
                if call["name"] in SPAWN:  # the subagent is done; its report belongs to the parent's turn
                    child = self._current.get(call_id)  # the stream keys a subagent by this call
                    if child is not None and kind == "ok":
                        child.stop = "end_turn"
                    if kind == "ok" and text and not launched:  # a launch receipt is not the report
                        call["turn"].credential |= _secret(text)
                        call["turn"].parts.append(_report(text))
            if kind == "error":
                turn = self._current.get(key) or self._open(key, "", anchor=uid, start=start)
                turn.credential |= _secret(failed.get(call_id))
                self._fail(turn, call, text)
                turn.ended = at
        if prompted and opened is None:
            # a prompt that is nothing but tags reads as harness text, and still begins a turn
            asked = _strip_reminders("\n\n".join(texts))
            opened = self._open(key, _text(asked, USER_CHARS), anchor=uid, start=start)
            opened.started = opened.ended = at
            opened.prompted, opened.credential = True, _secret(asked)
        turn = self._current.get(key)
        if turn is not None:
            turn.context_chars += context

    def _assistant(self, message: Dict[str, Any], key: str, start: int, at: Optional[float]) -> None:
        message_id, model = _id(message.get("id")), _text(message.get("model"), 80) or None
        stop = _id(message.get("stop_reason")) or None
        usage = message.get("usage")
        if message_id and isinstance(usage, dict):
            old = self._usage.get(message_id)
            # until a stop reason arrives the output count is the one the reply started with
            self._observe(message_id, model, {k: _count(usage.get(k)) for k in TOKEN_FIELDS},
                          estimated=not stop and (old is None or old["estimated"]), at=at)
        turn = self._current.get(key) or self._orphan(key, start)
        if turn is None:
            return
        if message_id:
            turn.message_ids.add(message_id)
        if message_id != turn.message_id:
            turn.message_id, turn.stop = message_id, None
        turn.stop = stop or turn.stop
        turn.model = model or turn.model
        turn.ended = at
        turn.started = at if turn.started is None else turn.started
        for block in message.get("content") or []:
            if block.get("type") == "text" and str(block.get("text") or "").strip():
                turn.credential |= _secret(str(block["text"]))
                turn.parts.append(_text(block["text"], ASSISTANT_CHARS))
            elif block.get("type") == "tool_use":
                call_id = _id(block.get("id"))
                if call_id and call_id in self._byid:
                    continue
                args = block.get("input")
                turn.credential |= _secret(*(args.values() if isinstance(args, dict) else ()))
                call = self._call(turn, call_id, block.get("name"), args)
                if self.reports and (body := _report_body(call["name"], args)):
                    call["report"] = _report_part(body)  # joins the turn once the call has succeeded
                if call["name"] in SPAWN and isinstance(args, dict):
                    call["task"] = _text(args.get("prompt"), USER_CHARS)
                if call["name"] == HANDBACK and (report := _handback_text(json.dumps(args))):
                    turn.parts.append(_report(report))

    def _orphan(self, key: str, start: int) -> Optional[_Turn]:
        """A reply with no turn to join: a subagent whose task only its parent's call recorded."""
        call = self._byid.get(key) if key != MAIN else None
        if call is None or "task" not in call:
            return None
        turn = self._open(key, call["task"], parent_task=True, start=start)
        turn.credential = call["turn"].credential
        return turn


class ClaudeStream(_ClaudeMessages):
    """``claude -p --output-format stream-json --verbose``. The stream does not carry the prompt, so the
    host passes the one it started the run with. An ``assistant`` event has the output count its reply
    started with; ``--include-partial-messages`` adds the ``stream_event``s that report the final one."""

    def __init__(self, identity: Identity, *, prompt: str = "", **kw: Any) -> None:
        super().__init__(identity, **kw)
        self.prompt = _prompt(prompt)
        self._secret_prompt = _secret(prompt)
        self._replying: Dict[str, str] = {}  # parent tool id -> the reply its partial events belong to

    def _partial(self, event: Dict[str, Any]) -> None:
        raw, parent = event["event"], _id(event.get("parent_tool_use_id"))
        if raw.get("type") == "message_start":
            message_id = self._replying[parent] = _id(raw["message"].get("id"))
            model, usage, final = _text(raw["message"].get("model"), 80) or None, raw["message"].get("usage"), False
        elif raw.get("type") == "message_delta":
            message_id, model, usage = self._replying.get(parent, ""), None, raw.get("usage")
            final = bool(raw["delta"].get("stop_reason"))
        else:
            return
        if message_id and isinstance(usage, dict):
            old = self._usage.get(message_id)
            self._observe(message_id, model, {k: _count(usage.get(k)) for k in TOKEN_FIELDS},
                          estimated=not final and (old is None or old["estimated"]))

    def _record(self, event: Dict[str, Any], start: int) -> None:
        kind = event.get("type")
        if kind == "stream_event":
            self.session_id = _id(event.get("session_id")) or self.session_id
            self._partial(event)
            return
        if kind not in ("system", "user", "assistant", "result"):
            return  # other events add nothing to a turn
        self.session_id = _id(event.get("session_id")) or self.session_id
        if MAIN not in self._current:
            self._open(MAIN, self.prompt).credential = self._secret_prompt
        if kind in ("user", "assistant"):
            parent = event.get("parent_tool_use_id")
            self._message(event, (_id(parent) or "subagent") if parent else MAIN, start, None)  # stream records carry no time
        elif kind == "result":
            turn = self._current[MAIN]
            turn.stop = "end_turn" if event.get("subtype") == "success" and not event.get("is_error") else "error"


def _timestamp(value: Any) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class ClaudeTranscript(_ClaudeMessages):
    """Records of one transcript file: a session's own, or one of its subagents'."""

    def _record(self, event: Dict[str, Any], start: int) -> None:
        kind = event.get("type")
        attachment = event.get("attachment")
        if kind == "attachment" and isinstance(attachment, dict) and attachment.get("type") == "queued_command":
            kind = "user"
            event = {**event, "type": kind, "message": {"content": attachment.get("prompt") or ""},
                     **({"origin": attachment["origin"]} if "origin" in attachment else {})}
        if kind not in ("user", "assistant") or event.get("isMeta") or event.get("isCompactSummary"):
            return
        self.session_id = _id(event.get("sessionId")) or self.session_id
        key = (_id(event.get("agentId")) or "sidechain") if event.get("isSidechain") else MAIN
        self._message(event, key, start, _timestamp(event.get("timestamp")))


class CodexStream(_Adapter):
    """``codex exec --json``. ``turn.completed`` reports the thread's running total: a usage record is
    the difference from the previous one. A resumed thread needs the host's last total as ``baseline``;
    without it the first record also counts earlier turns and is marked ``estimated``."""

    def __init__(self, identity: Identity, *, prompt: str = "", resumed: bool = False,
                 baseline: Optional[Dict[str, int]] = None, **kw: Any) -> None:
        super().__init__(identity, **kw)
        self.prompt = _prompt(prompt)
        self.total = dict(baseline) if baseline is not None else None  # the latest cumulative snapshot
        self._unknown_baseline = resumed and baseline is None
        self._items: Dict[Tuple[str, str], Dict[str, Any]] = {}
        self._snapshots = 0

    def _turn(self) -> _Turn:
        turn = self._current.get(MAIN)
        if turn is None or turn.stop is not None:
            turn = self._open(MAIN, self.prompt if turn is None else "")
        return turn

    def _record(self, event: Dict[str, Any], start: int) -> None:
        kind = event.get("type")
        if kind == "thread.started":
            self.session_id = _id(event.get("thread_id")) or self.session_id
        elif kind == "turn.started":
            self._turn()
        elif kind in ("item.started", "item.completed"):
            self._item(event["item"], done=kind == "item.completed")
        elif kind == "turn.completed":
            turn = self._current.get(MAIN) or self._turn()  # a repeated one opens nothing
            turn.stop = "end_turn"
            if isinstance(event.get("usage"), dict):
                self._snapshot(turn, event["usage"])
        elif kind in ("turn.failed", "error"):
            error = event.get("error")
            message = (error.get("message") if isinstance(error, dict) else None) or event.get("message")
            turn = self._current.get(MAIN) or self._turn()
            turn.stop = "error"
            if message:
                turn.parts.append("[API ERROR] " + _text(message, ERROR_CLIP))

    def _item(self, item: Dict[str, Any], *, done: bool) -> None:
        kind, item_id = item.get("type"), _id(item.get("id"))
        if kind == "agent_message":
            if done and item.get("text"):
                self._turn().parts.append(_text(item["text"], ASSISTANT_CHARS))
            return
        if kind == "command_execution":
            name, args = "shell", {"command": item.get("command")}
        elif kind == "file_change":
            name, args = "file_change", {"path": " ".join(str(c.get("path")) for c in item.get("changes") or [])}
        elif kind == "mcp_tool_call":
            name, args = f"mcp:{item.get('server')}.{item.get('tool')}", item.get("arguments")
        elif kind == "web_search":
            name, args = "web_search", {"query": item.get("query")}
        else:
            return  # reasoning, todo lists and item types not seen before
        turn = self._turn()
        key = (turn.turn_id, item_id)  # item ids restart with every process
        call = self._items.get(key) if item_id else None
        if call is None:
            call = self._items[key] = self._call(turn, "", name, args)
        if not done or call["err"] is not None:
            return
        if item.get("status") in ("failed", "declined") or item.get("exit_code") not in (0, None) or item.get("error"):
            error = item.get("error")
            self._fail(turn, call, str(item.get("aggregated_output")
                                       or (error.get("message") if isinstance(error, dict) else error)
                                       or item.get("status") or f"exit {item.get('exit_code')}"))
        else:
            call["err"] = False

    def _snapshot(self, turn: _Turn, usage: Dict[str, Any]) -> None:
        now = {k: _count(usage.get(k)) for k in ("input_tokens", "cached_input_tokens", "output_tokens")}
        if any(v is None for v in now.values()):
            return
        previous = self.total
        reset = previous is not None and any(now[k] < previous.get(k, 0) for k in now)
        if reset:
            previous = None  # the total restarted
        if previous == now:
            return  # the same snapshot again
        delta = {k: now[k] - (previous or {}).get(k, 0) for k in now}
        unbaselined = self._unknown_baseline
        estimated = reset or self._unknown_baseline
        self.total, self._unknown_baseline = now, False
        self._snapshots += 1  # counts alone can repeat (after a restart), and an id must not overwrite
        # run ids repeat across projects, and turn ids are derived from them
        self._observe(f"{self.identity.project}:{self.identity.run_id}:{turn.turn_id}:{self._snapshots}", None, {
            "input_tokens": max(0, delta["input_tokens"] - delta["cached_input_tokens"]),
            "cache_read_input_tokens": delta["cached_input_tokens"],
            "output_tokens": delta["output_tokens"]}, estimated,
            total=now, **({"unbaselined": True} if unbaselined else {}))


# What Codex puts in a thread's history as a user message: context, not a request.
_INJECTED = ("<environment_context>", "# AGENTS.md", "<user_instructions>")


class CodexRollout(_Adapter):
    """Records of one rollout file (``$CODEX_HOME/sessions/…/rollout-*.jsonl``), one thread's history.

    A turn runs from ``task_started`` to ``task_complete``; its id comes from the thread id (the
    ``session_meta`` record, first in the file) and Codex's turn id. Request, reply and tool calls are
    read from the ``item_completed`` events only: the ``response_item`` records repeat them and carry
    the injected context. Their tool arguments are still checked for credentials."""

    def __init__(self, identity: Identity, **kw: Any) -> None:
        super().__init__(identity, **kw)
        self._key = MAIN
        self._seen: set = set()  # (turn id, item id): a repeated item adds nothing
        self._replies: Dict[str, set] = {}  # turn id -> the replies it holds, as written

    def _record(self, event: Dict[str, Any], start: int) -> None:
        kind, payload, at = event.get("type"), event.get("payload"), _timestamp(event.get("timestamp"))
        if kind == "session_meta":
            self.session_id = _id(payload.get("id")) or self.session_id
            if payload.get("thread_source") == "subagent":
                self._key = "subagent"
            return
        if kind not in ("event_msg", "response_item", "turn_context"):
            return
        sub = payload.get("type")
        if kind == "event_msg" and sub == "task_started":
            self._begin(payload, start, at)
            return
        turn = self._current.get(self._key)
        if turn is None:
            return
        if kind == "turn_context":
            turn.model = _text(payload.get("model"), 80) or turn.model
        elif kind == "response_item":
            if sub in ("custom_tool_call", "function_call"):
                turn.credential |= _secret(payload.get("input"), payload.get("arguments"))
        elif sub == "item_completed":
            self._done(turn, payload["item"])
            turn.ended = at
        elif sub == "task_complete":
            last = str(payload.get("last_agent_message") or "")
            if last:
                self._reply(turn, last)
            turn.stop, turn.ended = "end_turn", at
        elif sub == "turn_aborted":
            turn.stop, turn.ended = "interrupted", at
        elif sub == "error" and payload.get("message"):
            turn.credential |= _secret(str(payload["message"]))
            turn.parts.append("[API ERROR] " + _text(payload["message"], ERROR_CLIP))
            turn.ended = at

    def _begin(self, payload: Dict[str, Any], start: int, at: Optional[float]) -> None:
        turn_id = _id(payload.get("turn_id"))
        if not turn_id or not self.session_id:
            self.skipped += 1
            self._current.pop(self._key, None)  # what follows belongs to no known turn
            return
        turn = self._open(self._key, "", anchor=f"{self.session_id}|{turn_id}", start=start,
                          parent_task=self._key != MAIN)
        turn.started = turn.ended = at

    def _reply(self, turn: _Turn, text: str) -> None:
        held = self._replies.setdefault(turn.turn_id, set())
        if not text.strip() or text.strip() in held:
            return
        held.add(text.strip())
        turn.credential |= _secret(text)
        turn.parts.append(_text(text, ASSISTANT_CHARS))

    def _done(self, turn: _Turn, item: Dict[str, Any]) -> None:
        kind, item_id = item.get("type"), _id(item.get("id"))
        if item_id:
            if (turn.turn_id, item_id) in self._seen:
                return
            self._seen.add((turn.turn_id, item_id))
        if kind in ("UserMessage", "AgentMessage"):
            text = _raw(item.get("content"))
            if kind == "AgentMessage":
                self._reply(turn, text)
                return
            asked = _strip_reminders(text).strip()
            if not asked or asked.startswith(_INJECTED):
                return
            turn.credential |= _secret(text)
            asked = assignment_text(asked) or asked
            turn.user = clip("\n\n".join(filter(None, (turn.user, _text(asked, USER_CHARS)))), USER_CHARS)
            return
        if kind == "CommandExecution":
            name, args = "shell", {"command": item.get("command")}
        elif kind == "FileChange":
            changes = item.get("changes") or []
            paths = changes if isinstance(changes, dict) else [c.get("path") for c in changes]
            name, args = "file_change", {"path": " ".join(map(str, paths))}
        elif kind == "McpToolCall":
            name, args = f"mcp:{item.get('server')}.{item.get('tool')}", item.get("arguments")
        elif kind == "WebSearch":
            name, args = "web_search", {"query": item.get("query")}
        else:
            return  # reasoning, hook prompts and item types not seen before
        turn.credential |= _secret(*(args.values() if isinstance(args, dict) else (args,)))
        call = self._call(turn, "", name, args)
        error = item.get("error")
        if item.get("status") in ("failed", "declined") or item.get("exit_code") not in (0, None) or error:
            output = str(item.get("aggregated_output")
                         or (error.get("message") if isinstance(error, dict) else error)
                         or item.get("status") or f"exit {item.get('exit_code')}")
            turn.credential |= _secret(output)
            self._fail(turn, call, output)
        else:
            call["err"] = False
            if self.reports and (body := _report_body(name, args)):
                turn.parts.append(_report_part(body))


__all__ = ["EXTRACTOR", "ClaudeStream", "ClaudeTranscript", "CodexRollout", "CodexStream", "Identity",
           "TOKEN_FIELDS"]
