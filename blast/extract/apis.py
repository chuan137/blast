"""Read model-API traffic: what an agent sent (request body) and what came back (stream or JSON).

Three wire formats, detected from the URL path and the payloads themselves:

    anthropic   POST /v1/messages              (Claude Code)
    chat        POST /v1/chat/completions      (OpenAI chat; also Ollama, vLLM, LM Studio)
    responses   POST /v1/responses             (OpenAI Responses; Codex)

Everything is normalized to ``Message``/``Part`` (requests) and ``Response`` (replies), with
stop reasons mapped onto Anthropic's names: ``end_turn``, ``tool_use``, ``max_tokens``, ...
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from ..sse import iter_messages

ANTHROPIC, CHAT, RESPONSES = "anthropic", "chat", "responses"

# Stop reasons after which the agent waits for the user: the turn is over.
TURN_END = frozenset({"end_turn", "stop_sequence", "max_tokens", "refusal", "content_filter"})
_CHAT_STOP = {"stop": "end_turn", "tool_calls": "tool_use", "function_call": "tool_use",
              "length": "max_tokens", "content_filter": "content_filter"}


@dataclass
class Part:
    kind: str                      # text | tool_use | tool_result | image | document
    text: str = ""
    name: Optional[str] = None     # tool name (tool_use)
    is_error: bool = False         # tool_result reported an error


@dataclass
class Message:
    role: str                      # user | assistant
    parts: List[Part] = field(default_factory=list)
    cached: bool = False           # carries a cache breakpoint (Anthropic ``cache_control``)

    def text(self) -> str:
        return "\n".join(p.text for p in self.parts if p.kind == "text" and p.text)


@dataclass
class Response:
    provider: str
    text: str = ""
    tool_uses: List[Part] = field(default_factory=list)
    stop_reason: Optional[str] = None
    model: Optional[str] = None
    usage: Dict[str, int] = field(default_factory=dict)
    error: Optional[str] = None    # the API's own error message, if it sent one
    bad_frames: int = 0            # stream frames that were not JSON
    message_id: Optional[str] = None  # the reply's id (Anthropic ``msg_...``), which threaded requests name

    @property
    def ends_turn(self) -> bool:
        return self.stop_reason in TURN_END and not self.tool_uses


def detect_provider(path: str, body: Any = None, raw: str = "") -> Optional[str]:
    p = (path or "").split("?")[0].rstrip("/")
    if p.endswith("/messages"):
        return ANTHROPIC
    if p.endswith("/chat/completions"):
        return CHAT
    if p.endswith("/responses"):
        return RESPONSES
    # No path (replayed logs): go by the reply, then the request.
    head = raw[:4000]
    if "message_start" in head or "content_block" in head or '"type": "message"' in head \
            or '"type":"message"' in head:
        return ANTHROPIC
    if "response.created" in head or "response.output" in head or '"object": "response"' in head \
            or '"object":"response"' in head:
        return RESPONSES
    if '"choices"' in head:
        return CHAT
    if isinstance(body, dict):
        if "input" in body:
            return RESPONSES
        if "messages" in body:
            return ANTHROPIC if body.get("system") is not None or "anthropic_version" in body else CHAT
    return None


def is_model_call(method: str, path: str) -> bool:
    """POSTs that run the model; not token counting, model listing, batches, ..."""
    p = (path or "").split("?")[0].rstrip("/")
    return method == "POST" and (p.endswith("/messages") or p.endswith("/chat/completions")
                                 or p.endswith("/responses"))


# -- requests ------------------------------------------------------------------------------

def _blocks_text(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for b in content:
            if isinstance(b, str):
                out.append(b)
            elif isinstance(b, dict):
                if b.get("type") in ("text", "input_text", "output_text"):
                    out.append(b.get("text") or "")
                elif b.get("type") in ("image", "image_url", "input_image"):
                    out.append("[image]")
        return "\n".join(x for x in out if x)
    if isinstance(content, dict):
        return _blocks_text([content])
    return str(content)


def _anthropic_message(m: Dict[str, Any]) -> Message:
    msg = Message(role=m.get("role", "user"))
    content = m.get("content")
    if isinstance(content, str):
        msg.parts.append(Part("text", content))
        return msg
    msg.cached = any(isinstance(b, dict) and b.get("cache_control") for b in content or [])
    for b in content or []:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            msg.parts.append(Part("text", b.get("text") or ""))
        elif t == "tool_result":
            msg.parts.append(Part("tool_result", _blocks_text(b.get("content")), is_error=bool(b.get("is_error"))))
        elif t in ("tool_use", "server_tool_use"):
            msg.parts.append(Part("tool_use", json.dumps(b.get("input") or {}, ensure_ascii=False), name=b.get("name")))
        elif t == "image":
            msg.parts.append(Part("image", "[image]"))
        elif t == "document":
            msg.parts.append(Part("document", "[document]"))
    return msg


def _chat_message(m: Dict[str, Any]) -> Optional[Message]:
    role = m.get("role")
    if role in ("system", "developer"):
        return None
    if role == "tool":
        return Message("user", [Part("tool_result", _blocks_text(m.get("content")))])
    msg = Message("assistant" if role == "assistant" else "user")
    text = _blocks_text(m.get("content"))
    if text:
        msg.parts.append(Part("text", text))
    for tc in m.get("tool_calls") or []:
        fn = (tc or {}).get("function") or {}
        msg.parts.append(Part("tool_use", fn.get("arguments") or "", name=fn.get("name")))
    return msg


def _responses_items(inp: Any) -> List[Message]:
    if isinstance(inp, str):
        return [Message("user", [Part("text", inp)])]
    out: List[Message] = []
    for item in inp or []:
        if not isinstance(item, dict):
            continue
        t = item.get("type")
        if t == "function_call_output":
            out.append(Message("user", [Part("tool_result", _blocks_text(item.get("output")))]))
        elif t == "function_call":
            out.append(Message("assistant", [Part("tool_use", item.get("arguments") or "", name=item.get("name"))]))
        elif t in (None, "message") and item.get("role") in ("user", "assistant"):
            text = _blocks_text(item.get("content"))
            out.append(Message(item["role"], [Part("text", text)] if text else []))
    return out


def request_messages(provider: str, body: Any) -> Tuple[List[Message], bool]:
    """(conversation messages, whether the request offered tools). System prompts are dropped."""
    if not isinstance(body, dict):
        return [], False
    has_tools = bool(body.get("tools"))
    if provider == ANTHROPIC:
        return [_anthropic_message(m) for m in body.get("messages") or [] if isinstance(m, dict)], has_tools
    if provider == CHAT:
        msgs = [_chat_message(m) for m in body.get("messages") or [] if isinstance(m, dict)]
        return [m for m in msgs if m is not None], has_tools
    if provider == RESPONSES:
        return _responses_items(body.get("input")), has_tools
    return [], has_tools


# -- responses -----------------------------------------------------------------------------

def _anthropic(events: List[Dict[str, Any]]) -> Response:
    r = Response(ANTHROPIC)
    text: List[str] = []
    blocks: Dict[int, Dict[str, Any]] = {}
    for ev in events:
        t = ev.get("type")
        if t == "message_start":
            m = ev.get("message") or {}
            r.model = m.get("model")
            r.message_id = m.get("id")
            _add_usage(r.usage, m.get("usage"))
        elif t == "content_block_start":
            b = dict(ev.get("content_block") or {})
            b.setdefault("_json", [])
            blocks[ev.get("index", len(blocks))] = b
            if b.get("type") == "text" and b.get("text"):
                text.append(b["text"])
        elif t == "content_block_delta":
            d = ev.get("delta") or {}
            if d.get("type") == "text_delta":
                text.append(d.get("text") or "")
            elif d.get("type") == "input_json_delta":
                blocks.setdefault(ev.get("index", -1), {"_json": []})["_json"].append(d.get("partial_json") or "")
        elif t == "message_delta":
            d = ev.get("delta") or {}
            r.stop_reason = d.get("stop_reason") or r.stop_reason
            _add_usage(r.usage, ev.get("usage"))
        elif t == "error":
            r.error = (ev.get("error") or {}).get("message") or json.dumps(ev.get("error"))
        elif t == "message":  # non-streaming reply
            r.model = ev.get("model")
            r.message_id = ev.get("id")
            r.stop_reason = ev.get("stop_reason")
            _add_usage(r.usage, ev.get("usage"))
            for i, b in enumerate(ev.get("content") or []):
                if b.get("type") == "text":
                    text.append(b.get("text") or "")
                elif b.get("type") in ("tool_use", "server_tool_use"):
                    blocks[i] = {**b, "_json": [json.dumps(b.get("input") or {}, ensure_ascii=False)]}
    for _, b in sorted(blocks.items()):
        if b.get("type") in ("tool_use", "server_tool_use"):
            args = "".join(b["_json"]) or (json.dumps(b["input"], ensure_ascii=False) if b.get("input") else "")
            r.tool_uses.append(Part("tool_use", args, name=b.get("name")))
    r.text = "".join(text)
    return r


def _chat(events: List[Dict[str, Any]]) -> Response:
    r = Response(CHAT)
    text: List[str] = []
    calls: Dict[int, Dict[str, Any]] = {}
    for ev in events:
        if "error" in ev and not ev.get("choices"):
            err = ev["error"]
            r.error = err.get("message") if isinstance(err, dict) else str(err)
        r.model = ev.get("model") or r.model
        _add_usage(r.usage, ev.get("usage"))
        for ch in ev.get("choices") or []:
            d = ch.get("delta") or ch.get("message") or {}
            if d.get("content"):
                text.append(d["content"] if isinstance(d["content"], str) else _blocks_text(d["content"]))
            for i, tc in enumerate(d.get("tool_calls") or []):
                c = calls.setdefault(tc.get("index", i), {"name": None, "args": []})
                fn = tc.get("function") or {}
                c["name"] = fn.get("name") or c["name"]
                c["args"].append(fn.get("arguments") or "")
            if ch.get("finish_reason"):
                r.stop_reason = _CHAT_STOP.get(ch["finish_reason"], ch["finish_reason"])
    r.tool_uses = [Part("tool_use", "".join(c["args"]), name=c["name"]) for _, c in sorted(calls.items())]
    r.text = "".join(text)
    return r


def _responses(events: List[Dict[str, Any]]) -> Response:
    r = Response(RESPONSES)
    text: List[str] = []
    final: Optional[Dict[str, Any]] = None
    for ev in events:
        t = ev.get("type")
        if t == "response.output_text.delta":
            text.append(ev.get("delta") or "")
        elif t == "response.output_item.done":
            item = ev.get("item") or {}
            if item.get("type") == "function_call":
                r.tool_uses.append(Part("tool_use", item.get("arguments") or "", name=item.get("name")))
        elif t in ("response.completed", "response.incomplete", "response.failed"):
            final = ev.get("response") or {}
        elif t == "error":
            r.error = ev.get("message") or json.dumps(ev)
        elif ev.get("object") == "response":  # non-streaming reply
            final = ev
            for item in ev.get("output") or []:
                if item.get("type") == "message":
                    text.append(_blocks_text(item.get("content")))
                elif item.get("type") == "function_call":
                    r.tool_uses.append(Part("tool_use", item.get("arguments") or "", name=item.get("name")))
    if final is not None:
        r.model = final.get("model")
        u = final.get("usage") or {}
        _add_usage(r.usage, {"input_tokens": u.get("input_tokens"), "output_tokens": u.get("output_tokens")})
        status = final.get("status")
        if status == "completed":
            r.stop_reason = "tool_use" if r.tool_uses else "end_turn"
        elif status == "incomplete":
            r.stop_reason = "max_tokens"
        elif status == "failed":
            r.error = r.error or ((final.get("error") or {}).get("message") or "response failed")
    r.text = "".join(text)
    return r


def _add_usage(acc: Dict[str, int], usage: Any) -> None:
    if not isinstance(usage, dict):
        return
    for k, v in usage.items():
        if isinstance(v, int) and not isinstance(v, bool):
            key = {"prompt_tokens": "input_tokens", "completion_tokens": "output_tokens"}.get(k, k)
            if key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
                # Streams repeat (cumulative) counts across events: keep the max, not the sum.
                acc[key] = max(acc.get(key, 0), v)


def parse_response(raw: str, provider: Optional[str] = None) -> Response:
    """A complete reply (SSE stream or one JSON body) as a ``Response``. Never raises:
    unreadable frames are counted in ``bad_frames``."""
    raw = raw or ""
    provider = provider or detect_provider("", None, raw) or ANTHROPIC
    events: List[Dict[str, Any]] = []
    bad = 0
    stripped = raw.lstrip()
    if stripped.startswith("{"):
        try:
            events.append(json.loads(stripped))
        except ValueError:
            bad += 1
    else:
        for msg in iter_messages(raw):
            if msg.data.strip() == "[DONE]":
                continue
            try:
                ev = json.loads(msg.data)
            except ValueError:
                bad += 1
                continue
            if isinstance(ev, dict):
                if msg.event and "type" not in ev:
                    ev["type"] = msg.event
                events.append(ev)
    if provider == CHAT:
        r = _chat(events)
    elif provider == RESPONSES:
        r = _responses(events)
    else:
        if events and events[0].get("type") == "error" and len(events) == 1:
            r = Response(ANTHROPIC, error=(events[0].get("error") or {}).get("message"))
        else:
            r = _anthropic(events)
    r.bad_frames = bad
    return r


def response_text(raw: str) -> str:
    """Visible text of a reply, like proxy/logger_proxy.py's helper of the same name."""
    return parse_response(raw).text


__all__ = ["ANTHROPIC", "CHAT", "RESPONSES", "TURN_END", "Message", "Part", "Response", "detect_provider",
           "is_model_call", "parse_response", "request_messages", "response_text"]
