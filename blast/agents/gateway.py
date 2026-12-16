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


def _dispatch(engine, task, run_id, request):
    from ..cli.common import _summary
    from ..cli.misc import task_refs
    from ..cli.report import _doc_value, _parse_booleans, _report_fields

    state = engine.get_blackboard_state(task)
    entries = state["entries"]
    start = next((r["started"] for r in pair_runs(entries)
                  if r["started"]["id"] == run_id and not r["finished"]), None)
    if not start or not start.get("item"):
        raise ValueError("no active item run")
    item = start["item"]
    op = request.get("op")
    identity = dict(project=engine.project_id, task=task, item=item, run=run_id)
    if any(request.get(k) != v for k, v in identity.items()):
        raise ValueError("wrong gateway target")
    allowed = start.get("sandbox_policy", {}).get("board_ops")
    if op == "hook_stop" and set(request) == set(identity) | {"token", "op"}:
        from .stop import item_owed
        if not isinstance(allowed, list) or "report" not in allowed:
            return None
        fleet = engine.task_fleet(task)
        return item_owed(state, task, item, fleet.role_traits(), fleet.templates())
    if not isinstance(allowed, list) or op not in allowed:
        raise ValueError("operation denied by run policy")
    extra = request.keys() - identity.keys() - {"op", "token"}
    if op == "ref" and extra == {"ref", "reason"}:
        from ..core.permissions import read_external_ref
        result = read_external_ref(engine, task, run_id, request["ref"], request["reason"], LIMIT)
        run_context.record_run(engine, task, run_id, result["path"], result["content"])
        return result
    if op == "context" and not extra - {"cards"}:
        from .context import task_context
        cards = request.get("cards", False)
        if not isinstance(cards, bool):
            raise ValueError("invalid cards option")
        result = task_context(engine, task, state=state, cards_only=cards)
        if not cards:
            run_context.record_run(engine, task, run_id)
        return result
    if op == "diff" and extra == {"range", "scope"}:
        from ..core.board_diff import message_diff, range_task
        from .ref_index import summarize_diff
        spec = request["range"]
        if not isinstance(spec, str) or range_task(spec) != task:
            raise ValueError("diff must target the current task")
        data = message_diff(state, spec, request["scope"])
        run_context.record_run(engine, task, run_id)
        return summarize_diff(engine.refs_dir(task), data)
    if op == "refs" and not extra - {"name"}:
        name = request.get("name")
        if name is not None and not isinstance(name, str):
            raise ValueError("invalid filename")
        ref = task_refs(engine, task, name, entries=entries)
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
    if op != "report" or extra - {"summary", "points", "form", "document", "fields", "blocked", "verified"}:
        raise ValueError("unsupported gateway operation")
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
                if request == {"op": "ping", "token": token}:
                    reply = _encode({"result": "pong"})
                else:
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
