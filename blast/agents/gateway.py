"""One private, short-lived Unix socket per run. No shell, argv or host file inputs."""
from __future__ import annotations

import json
import logging
import secrets
import socket
import socketserver
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from ..core import TaskClosedError, evidence, run_context
from ..core.forms import parse_form_doc
from ..core.items import ItemRejected
from ..core.runs import pair_runs

SOCKET = "BLAST_GATEWAY_SOCKET"
TOKEN = "BLAST_GATEWAY_TOKEN"
LIMIT = 2 ** 20


def _unsupported():
    raise ValueError("unsupported gateway operation")


def _op_ping(c):
    return "pong"


def _op_hook_stop(c):
    from .stop import item_owed
    if not isinstance(c.allowed, list) or "report" not in c.allowed:
        return None
    fleet = c.engine.task_fleet(c.task)
    return item_owed(c.state, c.task, c.item, fleet.role_traits(), fleet.templates())


def _op_ref(c):
    from ..core.permissions import read_external_ref
    if c.extra != {"ref", "reason"}:
        _unsupported()
    result = read_external_ref(c.engine, c.task, c.run_id, c.request["ref"], c.request["reason"], LIMIT)
    run_context.record_run(c.engine, c.task, c.run_id, result["path"], result["content"])
    return result


def _op_context(c):
    from .context import task_context
    if c.extra - {"cards"}:
        _unsupported()
    cards = c.request.get("cards", False)
    if not isinstance(cards, bool):
        raise ValueError("invalid cards option")
    result = task_context(c.engine, c.task, state=c.state, cards_only=cards)
    if not cards:
        run_context.record_run(c.engine, c.task, c.run_id)
    return result


def _op_diff(c):
    from ..core.board_diff import message_diff, range_task
    from .ref_index import summarize_diff
    if c.extra != {"range", "scope"}:
        _unsupported()
    spec = c.request["range"]
    if not isinstance(spec, str) or range_task(spec) != c.task:
        raise ValueError("diff must target the current task")
    data = message_diff(c.state, spec, c.request["scope"])
    run_context.record_run(c.engine, c.task, c.run_id)
    return summarize_diff(c.engine.refs_dir(c.task), data)


def _op_refs(c):
    from ..cli.misc import task_refs
    if c.extra - {"name"}:
        _unsupported()
    engine, task, run_id = c.engine, c.task, c.run_id
    name = c.request.get("name")
    if name is not None and not isinstance(name, str):
        raise ValueError("invalid filename")
    ref = task_refs(engine, task, name, entries=c.entries)
    if name is None:
        run_context.record_run(engine, task, run_id)
        return ref
    path = engine.resolve_ref_path(ref)
    if path.stat().st_size > LIMIT:
        raise ValueError("ref too large")
    result = engine.resolve_ref(ref)
    if not result or result.get("path") != ref or result.get("project") != engine.project_id:
        raise ValueError("invalid task ref")
    run_context.record_run(engine, task, run_id, ref, result["content"])
    return result


ASK_LIMIT = 20_000


def _op_ask(c):
    """One ``human`` child of the run's own item. The server builds the child; the client only
    supplies the question text and, optionally, ``questions``."""
    from ..cli.report import ask_child, questions_to_fields
    if c.extra - {"question", "questions"}:
        _unsupported()
    question = c.request.get("question")
    if not isinstance(question, str) or not question.strip() or len(question) > ASK_LIMIT:
        raise ValueError("ask needs the question for a person (text, at most 20000 characters)")
    raw = c.request.get("questions")
    fields = questions_to_fields(raw) if raw is not None else None
    engine, task, item = c.engine, c.task, c.item
    child = ask_child(engine, task, item, question, fields)
    keys = engine.yield_items(task, item, [child], roles=engine.task_fleet(task).role_traits(),
                              author=c.start["author"], agent_run={"run_id": c.run_id, "item": item})
    return {"id": keys[0], "task": task}


def _op_report(c):
    from ..cli.common import _summary
    from ..cli.report import _doc_value, _parse_booleans, _report_fields
    engine, task, run_id, item, request = c.engine, c.task, c.run_id, c.item, c.request
    start, entries = c.start, c.entries
    if c.extra - {"summary", "points", "form", "document", "fields", "blocked", "verified"}:
        _unsupported()
    if any(e.get("action") in ("REPORT", "BLOCKED", "STALE_REPORT") and e.get("item") == item
           for e in entries[entries.index(start) + 1:]):
        raise ValueError("already reported")
    if (not isinstance(request.get("form"), dict)
            or any(request.get(k) is not None and not isinstance(request[k], str)
                   for k in ("summary", "document"))
            or any(request.get(k) is not None and
                   (not isinstance(request[k], list) or not all(isinstance(v, str) for v in request[k]))
                   for k in ("points", "fields", "verified"))):
        raise ValueError("invalid report payload")
    if request.get("blocked") is not None:
        reason = request["blocked"]
        if (not isinstance(reason, str) or not reason.strip()
                or any(request.get(k) for k in ("summary", "document", "fields", "form", "verified"))):
            raise ValueError("--blocked takes only a reason and points")
        eid = engine.block_item(task, item, _summary(reason, request.get("points"), what="--blocked"),
                                author=start["author"], agent_run={"run_id": run_id, "item": item})
        return {"id": eid, "task": task}
    schema = _report_fields(engine, task, item)
    form = {}
    if request.get("document") is not None:
        doc = parse_form_doc(request["document"], ["summary", *schema])
        title = doc.pop("summary", None)
        form.update({k: _doc_value(schema[k], v) for k, v in doc.items()})
    else:
        title = None
    form.update(request["form"])
    _parse_booleans(SimpleNamespace(field=request.get("fields")), form, schema)
    summary = _summary(request.get("summary") or title, request.get("points"))
    conflict, warnings = evidence.check(engine, summary, form, form)
    if conflict:
        raise ValueError(conflict)
    eid = engine.report_item(task, item, summary, roles=engine.task_fleet(task).role_traits(),
                             author=start["author"], form=form or None, verified=request.get("verified"),
                             agent_run={"run_id": run_id, "item": item})
    return {"id": eid, "task": task, **({"warnings": warnings} if warnings else {})}


# op name -> handler. Its keys are ``core.sandbox.GATEWAY_BOARD_OPS`` plus the internal ops, so what a
# run policy may name and what the gateway serves cannot drift apart (tests/test_runs.py checks it).
OPS = {"context": _op_context, "refs": _op_refs, "ref": _op_ref, "diff": _op_diff, "report": _op_report,
       "ask": _op_ask, "hook_stop": _op_hook_stop, "ping": _op_ping}


def _dispatch(engine, task, run_id, request):
    op = request.get("op")
    if op == "ping":
        if request.keys() != {"op", "token"}:
            _unsupported()
        return _op_ping(None)
    state = engine.get_blackboard_state(task)
    entries = state["entries"]
    start = next((r["started"] for r in pair_runs(entries)
                  if r["started"]["id"] == run_id and not r["finished"]), None)
    if not start or not start.get("item"):
        raise ValueError("no active item run")
    item = start["item"]
    identity = dict(project=engine.project_id, task=task, item=item, run=run_id)
    if any(request.get(k) != v for k, v in identity.items()):
        raise ValueError("wrong gateway target")
    allowed = start.get("sandbox_policy", {}).get("board_ops")
    extra = request.keys() - identity.keys() - {"op", "token"}
    if op == "hook_stop":
        if extra:
            _unsupported()
    elif not isinstance(allowed, list) or op not in allowed:
        raise ValueError("operation denied by run policy")
    handler = OPS.get(op) if isinstance(op, str) else None
    if handler is None:
        _unsupported()
    ctx = SimpleNamespace(engine=engine, task=task, run_id=run_id, request=request, state=state,
                          entries=entries, start=start, item=item, allowed=allowed, extra=extra)
    return handler(ctx)


def _encode(data):
    raw = json.dumps(data, ensure_ascii=False).encode() + b"\n"
    if len(raw) > LIMIT:
        raise ValueError("gateway message exceeds 1 MiB")
    return raw


def _read(stream):
    raw = stream.readline(LIMIT + 1)
    if len(raw) > LIMIT or not raw.endswith(b"\n"):
        raise ValueError("invalid gateway message")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("expected gateway object")
    return data


@contextmanager
def run_gateway(engine, task, run_id):
    """Serve sequentially. The launcher passes the yielded variables only to this child."""
    from ..cli.common import CliError

    token = secrets.token_hex(32)

    class Handler(socketserver.StreamRequestHandler):
        timeout = 5

        def handle(self):
            try:
                request = _read(self.rfile)
                supplied = request.get("token")
                if not isinstance(supplied, str) or not secrets.compare_digest(token.encode(), supplied.encode()):
                    raise ValueError("invalid gateway credentials")
                # Launcher preflight runs while the runner still holds the board lock.
                reply = _encode({"result": _dispatch(engine, task, run_id, request)})
            except (CliError, ItemRejected, TaskClosedError, ValueError) as exc:
                reply = _encode({"error": str(exc)[:1024]})
            except Exception:
                logging.getLogger(__name__).exception("gateway request failed for %s", run_id)
                reply = _encode({"error": "gateway request failed"})
            try:
                self.wfile.write(reply)
            except OSError:
                pass

    with tempfile.TemporaryDirectory(prefix="blast-gw-", dir="/tmp") as directory:
        path = str(Path(directory).resolve() / "run.sock")
        with socketserver.UnixStreamServer(path, Handler) as server:
            thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            thread.start()
            try:
                yield {SOCKET: path, TOKEN: token}
            finally:
                server.shutdown()
                thread.join()


def call_gateway(env, request):
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(15)
        client.connect(env[SOCKET])
        client.sendall(_encode({**request, "token": env[TOKEN]}))
        with client.makefile("rb") as stream:
            reply = _read(stream)
    if "error" in reply:
        raise ValueError(reply["error"])
    return reply["result"]
