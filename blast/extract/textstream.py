"""Claude Code turns from the proxy's exchange log, read as a stream of text: what the user typed
(or queued, or accepted as a suggestion), plus the reply text with the context around failed calls."""
import hashlib
import json
import logging
import re
from collections import Counter
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

from ..setup.projects import list_projects

log = logging.getLogger("blast.extract.textstream")

# Prefix lists live here; `drift_report` shows what slips past them. Nothing is dropped from the report.
SIDE = ("[SUGGESTION MODE", "The user stepped away", "Describe your most recent action", "<fork-boilerplate>")
SIDE_START = ("CRITICAL: Respond with TEXT ONLY",)  # compaction summary request; anchored, since task prompts quote it
ROUTINE = ("Tool loaded.", "Base directory for this skill", "Stop hook", "This session is being continued",
           "Another Claude session sent a message")

ELEMENT = re.compile(r"\s*<([\w-]+)[^>]*>.*?</\1>\s*", re.S)
CMD = re.compile(r"\s*(?:<command-message>.*?</command-message>\s*)?<command-name>\s*/?(.*?)</command-name>\s*"
                 r"(?:<command-message>.*?</command-message>\s*)?(?:<command-args>(.*?)</command-args>\s*)?", re.S)
QUEUED = re.compile(r"The user sent a new message while you were working:\n(.*?)\n\nThis is how Claude Code", re.S)
INTERRUPT = re.compile(r"\[Request interrupted by user[^\]]*\]")
ASSIGNMENT = "<assignment "  # opens a scheduled agent's task text: XML, but it is the request
ENTRYPOINT = re.compile(r"cc_entrypoint=([\w-]+)")  # in Claude Code's billing header, the first system block
INPUT_PROMPT = re.compile(r"<input_prompt>(.*?)</input_prompt>", re.S)
SESSION_ID = re.compile(r'session_id\\?"\s*:\s*\\?"([0-9a-f-]{36})')
# Secrets. Every pattern is bounded or single-pass so a hostile multi-MB tool output stays linear.
_VALUE = r"(?=[\w./+=~-]{0,200}[\d./+=~-])[\w./+=~-]{8,}"  # unquoted value shape: 8+ chars holding a digit or symbol, so words stay
_KEY = r"(?:password|passwd|secret|token|api[_-]?key|access[_-]?key|authorization)[\w-]{0,30}"
SECRET = re.compile(r"(?im)(sk-[\w-]{16,}|gh[pousr]_\w{20,}|AKIA\w{16}|xox[abp]-[\w-]{10,}|bearer:?\s+(?:[\w.~+/=-]{16,}|" + _VALUE + r"|[a-z]{8,}(?=[\"'`]|\s*$))"
                    r"|eyJ[\w-]{5,}\.[\w-]{5,}\.[\w-]*"
                    r"|" + _KEY + r"[\"']?(?:=[\w./+=~-]{3,}|\s{0,3}[=:]\s{0,3}(?:\"[^\"\n]{1,200}\"|'[^'\n]{1,200}'|(?:(?:bearer|basic)\s+)?" + _VALUE + r")))")
URL_CREDS = re.compile(r"(?<=://)[^\s/:@]{1,100}:[^\s/@]{1,100}@")
PEM = re.compile(r"-----BEGIN [A-Z ]{0,30}PRIVATE KEY-----.*?(?:-----END [A-Z ]{0,30}PRIVATE KEY-----|\Z)", re.S)
# Secrets with no known format: the values of the registered projects' env, told apart by the variable's name.
SECRET_NAME = re.compile(r"(?i)token|key|secret|passw|credential|_pwd")
PLAIN_NAME = re.compile(r"(?i)_(url|uri|endpoint|path|file|dir|model)$")  # says where or which, not the secret
MIN_SECRET_CHARS = 8  # a shorter value ("test", "true") is an ordinary word in a turn
_KNOWN: ContextVar[Tuple[str, ...]] = ContextVar("blast_known_secrets", default=())
ERROR_CLIP = 1000  # chars of a failed call's output kept in the transcript
REPORT_CLIP = 6000  # chars of a subagent's final report kept (its SubagentHandback call, and the parent's Agent tool result)
HANDBACK = "SubagentHandback"
SPAWN = ("Agent", "Task")  # the parent's tool that starts a subagent; its result is the subagent's report
TASKING = SPAWN + ("SendMessage",)  # tools whose text arrives as a user message in another conversation (a task, a follow-up)
SIG_BLOCKS = 2  # system blocks that identify the speaker
ARG_KEYS = ("command", "file_path", "pattern", "path", "url", "query", "prompt", "description", "skill")


def _only_elements(t: str) -> bool:
    """True when the block is nothing but XML elements. Walks one element at a time: a repeated group backtracks exponentially."""
    pos = 0
    while pos < len(t):
        if not (m := ELEMENT.match(t, pos)):
            return False
        pos = m.end()
    return bool(t)


def _strip_reminders(t: str) -> str:
    """Remove <system-reminder>…</system-reminder> blocks in one pass (a regex rescans to the end for every unclosed opener)."""
    out, pos = [], 0
    while (i := t.find("<system-reminder>", pos)) >= 0 and (j := t.find("</system-reminder>", i)) >= 0:
        out.append(t[pos:i])
        pos = j + len("</system-reminder>")
    return "".join(out) + t[pos:]


def assignment_text(t: str) -> Optional[str]:
    """What a scheduled agent was asked, when ``t`` is its assignment: the input prompt, else all of it."""
    if not t.startswith(ASSIGNMENT):
        return None
    m = INPUT_PROMPT.search(t)
    return (m.group(1).strip() if m else "") or t


def entrypoint(req: Dict[str, Any]) -> str:
    """How the CLI that sent ``req`` was started ('cli', 'sdk-cli', ...); '' when the request does not say."""
    sysm = req.get("system")
    head = sysm if isinstance(sysm, str) else (sysm or [{}])[0].get("text", "")
    m = ENTRYPOINT.search(head)
    return m.group(1) if m else ""


def _h(s: str) -> str:
    return hashlib.sha1(s.encode()).hexdigest()[:10]


def _clean(text: str) -> Tuple[str, int]:
    """(what the user wrote in one text block, '' if harness noise; chars of harness text left out)."""
    t = _strip_reminders(text).strip()
    if (a := assignment_text(t)) is not None:
        return a, max(0, len(text) - len(a))
    if m := CMD.fullmatch(t):
        t = f"/{m.group(1).strip()} {(m.group(2) or '').strip()}".strip()
    elif m := QUEUED.match(t):  # a mid-turn prompt delivered beside a tool result
        t = m.group(1)
    t = INTERRUPT.sub("", t).strip()
    if not t or _only_elements(t) or t.startswith(ROUTINE):
        return "", len(text)
    return t, max(0, len(text) - len(t))


def _blocks(msg: Dict[str, Any]) -> Iterator[Tuple[str, str, Optional[str], int]]:
    """(kind, text, tool_use_id, harness chars) per block: user text, errored and ok tool results."""
    c = msg["content"]
    local = isinstance(c, list) and any("<local-command-stdout>" in str(b.get("text")) for b in c)  # /model: no model turn
    expanded = ""  # after a skill's command block comes its body (a local command's output is followed by typed text)
    for b in [{"type": "text", "text": c}] if isinstance(c, str) else c:
        if b.get("type") == "text":
            t, dropped = _clean(b["text"])
            if expanded and b["text"].startswith(("Base directory for this skill", expanded)):  # only the block right after the command
                expanded = ""
                yield "noise", "", None, len(b["text"])
                continue
            expanded = (not local and t.startswith("/") and bool(CMD.fullmatch(_strip_reminders(b["text"]).strip()))
                        and "# " + t.split()[0])  # a skill body opens with "# /name" or its base directory
            yield ("user" if t and not (local and t.startswith("/")) else "noise"), t, None, dropped
        elif b.get("type") == "tool_result":
            r = b.get("content")
            t = (r if isinstance(r, str) else " ".join(x if isinstance(x, str) else str(x.get("text") or "") if isinstance(x, dict) else ""
                                                      for x in r or [])).strip()
            if b.get("is_error"):  # kept in the transcript: redacted and clipped
                t = _redact(t)
                t = t if len(t) <= ERROR_CLIP else t[:ERROR_CLIP] + "…"
            yield ("error" if b.get("is_error") else "ok"), t, b.get("tool_use_id"), 0


def _is_side(req: Dict[str, Any]) -> bool:
    ms = req.get("messages") or []
    last = ms[-1]["content"] if ms else ""
    flat = last if isinstance(last, str) else " ".join(b.get("text", "") for b in last)
    lu = next((m["content"] for m in reversed(ms) if m.get("role") == "user"), "")  # a system notice may follow it
    lu_flat = lu if isinstance(lu, str) else " ".join(str(b.get("text", "")) for b in lu)
    sysm = req.get("system")
    head = sysm if isinstance(sysm, str) else (sysm or [{}])[0].get("text", "")
    threaded = (req.get("thread") or {}).get("type") == "continue"
    return (not ms or (not req.get("tools") and not threaded) or "cc_entrypoint=sdk" in head
            or any(p in flat for p in SIDE) or lu_flat.lstrip().startswith(SIDE_START) or ("<session>" in flat and "Write the title" in flat))


def _signature(req: Dict[str, Any]) -> str:
    """The system head: the opening system blocks without the per-request billing header and without the tool list.
    Half of a conversation's key, never a verdict on who is talking: it can change inside one session."""
    sysm = req.get("system")
    blocks = [sysm] if isinstance(sysm, str) else [b.get("text", "") for b in sysm or []]
    return _h(json.dumps([b for b in blocks if "billing" not in b[:40]][:SIG_BLOCKS]))


def _norm(t: str) -> str:
    return " ".join(t.split())


def _task_text(raw: str) -> str:
    """The text a tasking tool call sends to another conversation, normalised; '' if none."""
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        return ""
    return _norm(str(d.get("prompt") or d.get("message") or "")) if isinstance(d, dict) else ""


def _first_user(req: Dict[str, Any]) -> str:
    """The first user message of a request (the parent's task, for a subagent), hashed: it names the conversation."""
    for k in req.get("messages") or []:
        if k.get("role") == "user":
            c = k["content"]
            return _h(_strip_reminders(c if isinstance(c, str) else " ".join(str(b.get("text") or "") for b in c)).strip())
    return ""


def _reply(sse: str) -> Dict[str, Any]:
    """id, model, stop_reason, text blocks and tool calls [(id, name, input json)] of one streamed reply."""
    out: Dict[str, Any] = {"id": None, "model": None, "stop": None, "text": {}, "calls": {}}
    for line in sse.splitlines():
        if not line.startswith("data: "):
            continue
        try:
            e = json.loads(line[6:])
        except ValueError:
            continue
        kind, i = e.get("type"), e.get("index")
        if kind == "message_start":
            out["id"], out["model"] = e["message"].get("id"), e["message"].get("model")
        elif kind == "message_delta":
            out["stop"] = e["delta"].get("stop_reason") or out["stop"]
        elif kind == "content_block_start" and e["content_block"].get("type") == "tool_use":
            out["calls"][i] = [e["content_block"]["id"], e["content_block"]["name"], ""]
        elif kind == "content_block_delta":
            d = e["delta"]
            if d.get("type") == "text_delta":
                out["text"][i] = out["text"].get(i, "") + d["text"]
            elif i in out["calls"]:
                out["calls"][i][2] += d.get("partial_json", "")
    return {**out, "text": [out["text"][i] for i in sorted(out["text"])], "calls": [tuple(out["calls"][i]) for i in sorted(out["calls"])]}


@contextmanager
def env_secrets(home: Optional[Path]) -> Iterator[None]:
    """While open, redaction and ``has_credential`` also know the secret env values of every project of
    ``home``, as they are now. The values are held in memory only."""
    found = set()
    for project in list_projects(home) if home is not None else ():
        for name, value in project.env.items():
            value = value.strip()
            if len(value) >= MIN_SECRET_CHARS and SECRET_NAME.search(name) and not PLAIN_NAME.search(name):
                found.update((value, json.dumps(value, ensure_ascii=False)[1:-1]))  # also as it reads inside JSON
    token = _KNOWN.set(tuple(sorted(found, key=len, reverse=True)))  # longest first: one value may hold another
    try:
        yield
    finally:
        _KNOWN.reset(token)


def _redact(t: str) -> str:
    for value in _KNOWN.get():
        t = t.replace(value, "[REDACTED]")
    return SECRET.sub("[REDACTED]", URL_CREDS.sub("[REDACTED]@", PEM.sub("[REDACTED]", t)))


def has_credential(t: str) -> bool:
    """Whether ``t`` matches a redaction rule, or was already redacted. Known formats only, plus the
    env values of an open ``env_secrets``."""
    return "[REDACTED]" in t or _redact(t) != t


def _report(t: str) -> str:
    """A subagent's report as transcript text: redacted, then clipped."""
    t = _redact(t.strip())
    return t if len(t) <= REPORT_CLIP else t[:REPORT_CLIP] + "…"


def _handback_text(raw: str) -> str:
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        return ""
    return str(d.get("message") or "") if isinstance(d, dict) else ""


def _summ(name: str, raw: str, limit: int) -> str:
    try:
        d = json.loads(raw) if raw else {}
    except ValueError:
        d = {}
    v = next((d[k] for k in ARG_KEYS if k in d), None)
    s = f"{name}: {' '.join(str(json.dumps(d, ensure_ascii=False) if v is None and d else v or '').split())}"
    s = _redact(s)
    return s if len(s) <= limit else s[:limit - 1] + "…"


def _failed_call(calls: List[Dict[str, Any]], k: int, error: str) -> str:
    """The failing call ``calls[k]``, 2-3 calls before it, the next call that worked, and its output."""
    c = calls[k]
    pre = [_summ(p["name"], p["raw"], 100) for p in calls[max(0, k - 3):k]]
    rec = next((_summ(p["name"], p["raw"], 100) for p in calls[k + 1:] if p["err"] is False), None)
    return ("[CALL FAILED] " + _summ(c["name"], c["raw"], 200) + "\n" + "".join(f"  before: {p}\n" for p in pre)
            + (f"  recovered by: {rec}\n" if rec else "  recovered by: (none seen)\n") + "[ERROR] " + error)


def exchanges(path: Any) -> Iterator[Tuple[str, Dict[str, Any], str, int, Optional[str], Optional[float]]]:
    """(run session id, request, raw SSE, status, agent id, reply time) per model call in a capture log: `exchange` events,
    or `agent_request` / `agent_response` pairs (older logs), paired in order per session. The agent id is the
    ``x-claude-code-agent-id`` header: '' for a main-line call, the id for a subagent's, None when the log did not record it. The reply time (epoch seconds) is None in logs without it."""
    pending: Dict[str, List[Dict[str, Any]]] = {}  # per session: requests still waiting for their reply
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        sid, x = ev.get("session_id") or "", ev.get("data") or {}
        if not isinstance(x, dict):
            continue
        agent_id = ended = None
        if ev.get("event") == "exchange":
            req, raw, p, status = x.get("request"), x.get("raw_sse") or "", x.get("path") or "/v1/messages", x.get("status")
            if "agent_id" in x:
                agent_id = x["agent_id"] or ""
            ended = x.get("ended")
        elif ev.get("event") == "agent_request":
            pending.setdefault(sid, []).append(x)
            continue
        elif ev.get("event") == "agent_response" and pending.get(sid):
            raw, p, status = x.get("raw_sse") or "", x.get("path") or "/v1/messages", x.get("status")
            q = pending[sid]
            if len(q) > 1:  # a request lost its reply, or calls overlapped: pair by model, else drop them all (no permanent shift)
                same = [r for r in q if r.get("model") == _reply(raw)["model"]]
                q[:] = [r for r in q if r is not same[0]] if len(same) == 1 else []
                req = same[0] if len(same) == 1 else None
            else:
                req = q.pop(0)
            if req is None:
                continue
        else:
            continue
        if isinstance(req, dict) and p.startswith("/v1/messages") and "count_tokens" not in p:
            yield sid, req, raw, int(status or 200), agent_id, ended


def extract(path: Any, *, project: str = "", cwd: str = "", agent: str = "claude",
            stats: Optional[Dict[str, int]] = None) -> List[Dict[str, Any]]:
    """The turns in one capture log: a typed, queued or accepted prompt starts one; the reply text,
    tool counts and failed-call context up to the next prompt belong to it. A malformed exchange is skipped,
    logged and counted in ``stats['skipped']``; the rest of the session is kept."""
    seen, groups, cur, conv_of, calls, byid = set(), [], {}, {}, {}, {}
    run_id, waiting, skipped = "", {}, 0
    chain_of, last, tasks = {}, {}, {}  # (session, base key) -> conversation; session -> last one used; (session, task text) -> unclaimed tool_use_ids
    reported = set()  # (session, tool_use_id) of reports already appended: a retried request repeats them
    def step(req: Dict[str, Any], raw: str, status: int, agent_id: Optional[str], ended: Optional[float]) -> None:
        meta = json.dumps(req.get("metadata", {}))
        sid = m.group(1) if (m := SESSION_ID.search(meta)) else run_id
        if _is_side(req):
            return
        ms, th = req["messages"], req.get("thread") or {}
        threaded = th.get("type") == "continue"
        if threaded:  # only the new messages are sent
            new, anchor = ms, th["previous_message_id"]
        else:  # full history: the new ones are the tail after the last assistant message
            n = max([i for i, k in enumerate(ms) if k["role"] == "assistant"], default=-1)
            new = ms[n + 1:]
            anchor = (req.get("diagnostics") or {}).get("previous_message_id") or f"a{sum(k['role'] == 'assistant' for k in ms)}"
        parsed = [list(_blocks(k)) for k in new if k["role"] == "user"]
        fresh = not threaded and not any(k["role"] == "assistant" for k in ms)  # a new conversation's first request
        # No conversation is "main". One is found by the reply it continues (or the tool calls it answers), else by
        # its first user message and system head. One that opens with the text of an earlier Agent call is that call's subagent.
        owners = [byid[(sid, b["tool_use_id"])]["slot"] for k in ms if threaded and isinstance(k["content"], list)
                  for b in k["content"] if b.get("type") == "tool_result" and (sid, b.get("tool_use_id")) in byid]
        prev = anchor if threaded or "previous_message_id" in (req.get("diagnostics") or {}) else None
        base = f"{_signature(req)}:{_first_user(req)}"
        first = next((t for bl in parsed for kind, t, _, _ in bl if kind == "user"), "")
        if agent_id:  # the header names the subagent outright; no matching of task texts
            slot = f"agent:{agent_id}"
        elif fresh and agent_id is None and (tids := tasks.get((sid, _norm(first)))):  # a task, even when a sibling carries the same text
            slot = chain_of[(sid, base)] = f"{base}:{tids[0]}"
        elif (prev and prev in conv_of) or owners:
            slot = conv_of.get(prev) or owners[0]
        elif threaded:  # unknown reply id, no known tool call: the last conversation, unless the request failed (the client resends it in full)
            if status != 200 or sid not in last:
                return
            slot = last[sid]
        else:
            slot = chain_of.setdefault((sid, base), base)
        key = (sid, slot)
        for blocks in parsed:
            started = None
            for bi, (kind, t, tid, dropped) in enumerate(blocks):
                claim = None
                if kind in ("user", "error"):
                    dk = (sid, anchor, tid or _h(t), bi, agent_id)  # not the conversation (a retry may resolve it differently); the agent is stable
                    claim = tasks.get((sid, _norm(t))) if kind == "user" and agent_id is None else None  # an unclaimed task text is never a retry
                    if dk in seen and not claim:  # a retry of the same request ("yes" after another reply is new)
                        continue
                    seen.add(dk)
                c = byid.get((sid, tid))
                if c is not None and kind in ("error", "ok"):
                    c["err"] = kind == "error"
                g = cur.get(key)
                if kind == "ok" and c is not None and c["name"] in SPAWN and t:  # the subagent's report, in the parent's turn
                    if (pg := cur.get((sid, c["slot"]))) is not None and (sid, tid) not in reported:
                        reported.add((sid, tid))
                        pg["parts"].append(_report(t))
                if kind in ("ok", "noise"):
                    continue
                if kind == "user" or g is None:
                    g = cur[key] = {"session_id": sid, "user": t if kind == "user" else "", "parts": [], "ended": None, "entrypoint": entrypoint(req),
                                    "tools": Counter(), "tool_errors": 0, "stop": None, "model": None, "context_chars": 0,
                                    "parent_task": bool(claim) or bool(agent_id and kind == "user" and not any(x["slot"] == slot for x in groups)),
                                    "source": "subagent" if agent_id else None, "slot": slot, "turn_id": _h(f"{sid}:{slot}:{len(groups)}:{t}")}
                    if claim:
                        claim.pop(0)
                    groups.append(g)
                    started = g
                    if kind == "user":
                        continue
                g["parts"].append(t)
                g["tool_errors"] += 1
                if c is not None:
                    c["g"], c["ix"] = g, len(g["parts"]) - 1
            if (started or cur.get(key)) is not None:  # harness text beside a prompt belongs to the turn it starts
                (started or cur[key])["context_chars"] += sum(b[3] for b in blocks) + waiting.pop(key, 0)
            else:
                waiting[key] = waiting.get(key, 0) + sum(b[3] for b in blocks)
        if status == 200 and raw:
            r = _reply(raw)
            conv_of[r["id"]] = last[sid] = slot
            g = cur.get(key)
            for tid, name, args in r["calls"]:
                c = byid[(sid, tid)] = {"id": tid, "name": name, "raw": args, "err": None, "slot": slot}
                if name in TASKING and (txt := _task_text(args)):
                    tasks.setdefault((sid, txt), []).append(tid)
                calls.setdefault((sid, slot), []).append(c)
                if g is not None:
                    g["tools"][name] += 1
            if g is not None:
                g["parts"] += r["text"]
                if ended is not None:
                    g["ended"] = max(ended, g["ended"] or ended)
                for tid, name, args in r["calls"]:
                    if name == HANDBACK and (sid, tid) not in reported and (m := _handback_text(args)):
                        reported.add((sid, tid))
                        g["parts"].append(_report(m))
                g["stop"], g["model"] = r["stop"], r["model"] or g["model"]
    for run_id, req, raw, status, agent_id, ended in exchanges(path):
        try:
            step(req, raw, status, agent_id, ended)
        except (KeyError, AttributeError, TypeError, ValueError, IndexError) as e:  # one bad record must not lose the session
            skipped += 1
            log.warning("text-stream: skipped a malformed exchange in %s (%s: %s); %d skipped so far", path, type(e).__name__, e, skipped)
    if stats is not None:
        stats["skipped"] = skipped
    for cl in calls.values():
        for k, c in enumerate(cl):
            if c["err"] and "g" in c:
                c["g"]["parts"][c["ix"]] = _failed_call(cl, k, c["g"]["parts"][c["ix"]])
    return [{"turn_id": g["turn_id"], "session_id": g["session_id"], "model": g["model"], "ended": g["ended"], **({"entrypoint": g["entrypoint"]} if g["entrypoint"] else {}),
             "user": g["user"], "transcript": "\n\n".join(g["parts"]), "tools": dict(g["tools"]),
             "incomplete": g["stop"] != "end_turn", "tool_errors": g["tool_errors"], "context_chars": g["context_chars"],
             "source": g["source"] or ("subagent" if g["parent_task"] else "main"), "parent_task": g["parent_task"],
             "project": project, "cwd": cwd, "agent": agent, "run_id": run_id, "extractor": "textstream"} for g in groups]


def drift_report(paths: List[Any], top: int = 15) -> str:
    """Leading 40 chars shared by several prompts across logs: candidates for SIDE or ROUTINE. Report only."""
    c = Counter(t["user"][:40] for p in paths for t in extract(p) if t["user"])
    return "\n".join(f"{n:4d}  {s!r}" for s, n in c.most_common(top) if n > 1)
