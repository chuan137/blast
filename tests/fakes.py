"""Test doubles. Kept in a plain module (not conftest) so spawned worker
processes in the concurrency tests can import them too."""
import json
import re
import threading
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np

DIM = 64


def sse(*events):
    return "".join(f"event: {e.get('type', 'message')}\ndata: {json.dumps(e)}\n\n" for e in events)


def anthropic_reply(text=None, tool=None, stop="end_turn", model="claude-test", msg_id=None):
    evs = [{"type": "message_start", "message": {"id": msg_id, "model": model, "usage": {"input_tokens": 10}}}]
    i = 0
    if text:
        evs += [{"type": "content_block_start", "index": i, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": text[:3]}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "text_delta", "text": text[3:]}},
                {"type": "content_block_stop", "index": i}]
        i += 1
    if tool:
        name, args = tool
        js = json.dumps(args)
        evs += [{"type": "content_block_start", "index": i,
                 "content_block": {"type": "tool_use", "id": "toolu_1", "name": name, "input": {}}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": js[:5]}},
                {"type": "content_block_delta", "index": i, "delta": {"type": "input_json_delta", "partial_json": js[5:]}},
                {"type": "content_block_stop", "index": i}]
    evs += [{"type": "message_delta", "delta": {"stop_reason": stop}, "usage": {"output_tokens": 7}},
            {"type": "message_stop"}]
    return sse(*evs)


def body(messages, tools=True):
    """A Claude Code request: the last message of a main-loop request carries a cache breakpoint;
    a side call's prompt is a plain string without one."""
    if messages and isinstance(messages[-1].get("content"), list):
        last = dict(messages[-1], content=[dict(b) for b in messages[-1]["content"]])
        last["content"][-1]["cache_control"] = {"type": "ephemeral"}
        messages = messages[:-1] + [last]
    b = {"model": "claude-test", "system": [{"type": "text", "text": "You are Claude Code"}],
         "messages": messages, "max_tokens": 1000, "stream": True}
    if tools:
        b["tools"] = [{"name": "Bash", "input_schema": {}}]
    return b


def user(text):
    return {"role": "user", "content": [{"type": "text", "text": text}]}


ANTHROPIC_REPLY = anthropic_reply("Port 8443 is taken by nginx; use 9443.")


class FakeAPI(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        self.seen = []
        super().__init__(("127.0.0.1", 0), _FakeAPIHandler)
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


class _FakeAPIHandler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        req = json.loads(self.rfile.read(n) or b"null")
        self.server.seen.append({"path": self.path, "body": req,
                                 "headers": {k.lower(): v for k, v in self.headers.items()}})
        if self.path.startswith("/v1/messages/count_tokens"):
            data = json.dumps({"input_tokens": 12}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        elif req.get("model") == "bad":
            data = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": "nope"}}).encode()
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        else:  # stream with no length: body ends with the connection
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            raw = ANTHROPIC_REPLY.encode()
            for i in range(0, len(raw), 50):
                self.wfile.write(raw[i:i + 50])
                self.wfile.flush()


class FakeEmbedder:
    """Deterministic bag-of-words embedder: texts sharing words are similar.
    Uses crc32 rather than hash() so vectors match across processes."""

    def __init__(self, model_id: str = "fake-bow"):
        self.model_id = model_id
        self.calls = 0

    def encode(self, texts):
        self.calls += 1
        out = np.zeros((len(texts), DIM), dtype=np.float32)
        for i, text in enumerate(texts):
            for word in re.findall(r"[a-z0-9]+", text.lower()):
                out[i, zlib.crc32(word.encode()) % DIM] += 1.0
            norm = np.linalg.norm(out[i])
            if norm:
                out[i] /= norm
        return out


class SlowEmbedder(FakeEmbedder):
    """Blocks its first encode (the server's warmup load) until release() is called."""

    def __init__(self, model_id: str = "slow-model"):
        super().__init__(model_id)
        self.gate = __import__("threading").Event()

    def release(self):
        self.gate.set()

    def encode(self, texts):
        if not self.gate.wait(10):
            raise AssertionError("SlowEmbedder never released")
        return super().encode(texts)


class BrokenEmbedder:
    """Fails to load, like a model missing from the cache."""

    model_id = "broken-model"

    def encode(self, texts):
        from blast import EmbeddingUnavailable
        raise EmbeddingUnavailable("broken-model is not in the local cache")


TEST_PROJECT = "test"


def bound_engine(root, embedder=None, project=TEST_PROJECT):
    """A BlastEngine bound to `project` in home `root`, registering it on first use."""
    from pathlib import Path

    from blast import BlastEngine
    from blast.core.projects import ProjectExistsError, UnknownProjectError, init_project, load_project

    try:
        load_project(Path(root), project)
    except UnknownProjectError:
        try:
            init_project(Path(root), project)
        except ProjectExistsError:
            pass
    return BlastEngine(str(root), embedder=embedder, project=project)


# Old boards hold turn-based debate records (PROPOSE / SPIKE_RESULT / CRITIQUE / DECIDER_CHECK) that nothing
# writes any more. These helpers write them by hand, so the readers' compatibility with an old board stays tested.
def legacy_msg(engine, task, action, **fields):
    """Append a message record of any ``action`` (as an old writer did) and return its id."""
    import fcntl
    import time

    from blast.core.common import MSG, write_locked

    with open(engine.board_file(task), "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            state = engine._load_for_write(f, task)
            rid = engine._next_id(state, task, MSG)
            write_locked(f, {"id": rid, "task": task, "kind": MSG, "action": action,
                             "timestamp": time.time(), "author": "agent", **fields})
            return rid
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def legacy_turn(engine, task, action, summary, **fields):
    """An old PROPOSE / SPIKE_RESULT / CRITIQUE on the task's next turn."""
    turn = engine.get_blackboard_state(task)["current_turn"] + 1
    fields.setdefault("links", [])
    fields.setdefault("refs", [])
    return legacy_msg(engine, task, action, turn=turn, summary=summary, **fields)


def legacy_decide(engine, task, verdict, summary, **fields):
    """An old DECIDER_CHECK that ends the current turn."""
    t = engine.get_blackboard_state(task)
    rem = max(0, t["budget_max_turns"] - t["turns_used"])
    return legacy_msg(engine, task, "DECIDER_CHECK", verdict=verdict.upper(), turn=t["current_turn"],
                      budget_remaining=rem, summary=summary, refs=[], **fields)


def reopen_task(engine, task, extra_turns=1):
    """What a person's budget extension wrote: a TASK_UPDATED with more turns and status EXPLORING."""
    import fcntl

    with open(engine.board_file(task), "a+", encoding="utf-8") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            state = engine._load_for_write(f, task)
            budget = state["tasks"][task]["budget_max_turns"] + extra_turns
            entry = engine._event(state, task, "TASK_UPDATED", author="human",
                                  changes={"budget_max_turns": budget, "status": "EXPLORING"}, reason="reopened")
            engine._commit(f, state, entry)
            return entry["id"]
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)
