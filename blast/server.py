"""Blast server: one local process that keeps the embedding model loaded and
serves the dashboard, so short-lived agents don't each pay the model load.

    uv run blast-server                          # http://127.0.0.1:8765
    uv run blast-server --home ./test_blast_home
    uv run blast-server --no-embed               # dashboard only, no model
    uv run blast-server --no-agents              # no agent runs: dashboard and embeddings only

By default the server also runs the agents (blast/agents, docs/design/work-items.md) on every
project's running tasks (`blast set TASK --run running`, or the dashboard's Audit page): the
planner item the task handler adds, and the explorer and reviewer on the work items it emits.
Tasks that are not started are never touched; `--run paused` stops new items from starting and
`--run draft` takes a task out. A task's run state, cost cap, attempts and models live in
<project>/tasks/<task>/settings.json (blast/core/settings.py).

The dashboard is up as soon as the port is bound; the model loads in a
background thread. /embed requests that arrive meanwhile wait for that load
rather than failing, so agents share one load instead of each doing their own.

Embeddings (used by RemoteEmbedder):
    GET  /health  -> {"status": "ok" | "loading", "model": str, "dim": int | null, "blast_home": str}
                     503 {"status": "failed" | "unavailable", "error": str, ...}
                     when the model failed to load or the server runs with --no-embed
    POST /embed   {"texts": [str, ...]}
                  -> {"model": str, "dim": int, "embeddings": [[float, ...], ...]}

Dashboard (one server serves every project of the home):
    GET  /                          inspector UI
    GET  /api/projects              [{"id", "name", "repo", "repos", "roots", "open_tasks"}, ...]
    GET  /api/projects/sandbox?project=ID  read-only role x model sandbox matrix of the active fleet
    GET  /api/projects/srt?project=ID     which roles declare and may declare SRT (written by config POST)
    GET  /api/projects/config?project=ID   project role models, efforts and default agent language
    POST /api/projects/config?project=ID  update lang, models or efforts (null restores inheritance)
    GET  /api/state?project=ID      that project's tasks, folded from its tasks/*/board.jsonl; each
                                    with its work items by state ("items", "waiting_on_person",
                                    "held", "idle"; blast.dashboard.items_view)
    GET  /api/git?project=ID&task=T  the task's worktree (or checkout) now: path, exists, branch, dirty
                                    files, commits ahead/behind the root branch, merged; read-only
    GET  /api/diff?project=ID&task=T[&item=K]  what a task changed, reviewable: the task total (the worktree
                                    against its base while it exists, the recorded merge commit after the
                                    merge; read-only, it never writes the board) or, with item, that item's last run diff; each with files
                                    (+/-, status, hunks with line numbers), added, deleted, diff, source
                                    (worktree|commit|branch|none) and "items": the per-item totals to pick
                                    from. A merge found in git is recorded on the board (task "merge").
    GET  /api/live?project=ID       server-sent events: "refresh" on that blackboard's change
    GET  /api/file?project=ID&path=P  a workspace file a task cites, read-only: P is relative to
                                    one of the project's roots (or absolute inside one); hidden
                                    paths, binaries and files over 512 KB are refused
    GET  /api/rooms?project=ID[&room=r1&session=ID]  room list or meeting transcript
    GET  /api/rooms/file?project=ID&room=r1&name=NAME  shared attachment
    POST /api/rooms               {"project", "action", "room"?, ...} -> meeting detail
    GET  /api/tasks/buddy?project=ID&task=T  {"turns", "running": null|"chat"|"digest", "board_seq"}
    POST /api/tasks/buddy          {"project", "task", "action"? ("chat"|"clear"|"dismiss"|"check"), "question",
                                   "target"? ({"kind": "task"|"item"|"diff", "item"?, "path"?}), "turn_id"? (dismiss),
                                   "mode"? (check: digest|inspect|maintain_docs)}: Buddy's thread of the task
                                   (buddy.jsonl; /api/tasks/sidetask is an alias)
    GET  /api/memories/staging?project=ID[&status=S][&task=T]  staging candidates, newest first, with
                                    counts per status: {"project", "counts", "candidates"}
    GET  /api/memories/staging/item?project=ID&id=C  {"candidate" (with excerpt), "audits"}
    POST /api/memories/staging/promote?project=ID  {"id", "status", "summary", "category", "index_line"}
    POST /api/memories/staging/drop?project=ID     {"id", "status", "reason"}  -> {"id", "status"};
                                    409 if status is stale or an audit runs, 503 without an embedder
    POST /api/tasks/declare        {"project", "title", "goal"?, "constraints"?, "refs"?}: a draft task with its
                                   own worktree: {"status", "project", "task"}
    POST /api/tasks/todos          {"project", "task", "title"?, "todos": [{id?, text, cmd?, required?, type?}]}
    POST /api/items/preview        {"project", "task", "item"}: preview the fresh session's context
    POST /api/items/check          {"project", "task", "item", "form": {field: value}}: tick a checklist
    POST /api/items/<reply|approve|resolve|reject|retry|retry-comment|drop>
                                   {"project", "task", "item", "summary"? (reply, report: {"title", "points"} or a note,
                                    whose line 1 is the title), "reason"? (reject, drop),
                                    "note"? (retry, resolve), "open"? (reply: a comment on a thread root), "reply_to"? (reply), "author"?}  -> same core calls and refusals as
                                   blast bb reply|approve|reject|retry|drop; a refusal is a 409 with "next"
    POST /api/tasks/resolve        {"project", "task", "outcome"?, "summary"? ({"title", "points"} or a note), "author"?}
    POST /api/tasks/commit-draft   {"project", "task"}: {"message", "source": "llm"|"template", "error"?};
                                   read-only, never commits
    POST /api/tasks/message        {"project", "task", "text" ({"title", "points"} or a note), "fresh"?, "refs"?,
                                    "author"?, "reply_to"? (the record replied to)}
                                   -> a new director item, returning the record id and item key
    POST /api/tasks/config         {"project", "task", "state"? ("start"|"pause"|"resume"), "max_cost_usd"?,
                                    "max_attempts"? (number or null), "models"? ({role: model}),
                                    "director"? ("planner"|"none"),
                                    "add_tags"?, "remove_tags"?, "author"?}  -> one board record per change
project may be omitted while the home has exactly one project.

Event bus (blast/bus.py; the extractor and the pipeline talk through it):
    GET  /api/bus                   {"channels": [{"name", "bytes"}, ...]}
    GET  /api/bus/<channel>         server-sent events, one per bus event (id, event = type, data = JSON)
                                    ?since=<id>|end  ?types=a,b  ?follow=0  ?keepalive=<secs>
                                    resumes from the Last-Event-ID header when since is absent
    POST /api/bus/<channel>         {"type", "data"?, "source"?} -> {"event": {...}}

Ref files and attachments:
    POST /api/refs/<TASK>/upload?project=ID
                  multipart/form-data: "file" (with a filename) and optional "description", at most
                  10 MiB -> {"path": "refs/<TASK>/<name>", "filename", "kind", "mime_type",
                  "original_name", "description", "size"}; a taken name becomes name-2.ext.
                  403 when Origin is present and names another host or port than Host.
    GET  /api/file?project=ID&path=refs/<TASK>/<file> | <workspace path>
                  text -> JSON {"path", "filename", "lang", "content", ...}
                  image (png, jpg, webp, gif, svg; 10 MiB) -> the raw bytes with their Content-Type
                  and nosniff; svg also with a sandboxing Content-Security-Policy
                  any other binary under refs/ -> the raw bytes as a download

    uv run blast-server --learn  # + follow the "extract" channel: light-model gate, then writer (blast/pipeline)

Binds to localhost by default and has no auth: anything that can reach the
port can embed and write to the blackboard.
"""
from __future__ import annotations

import argparse
import email.parser
import email.policy
import hashlib
import inspect
import json
import logging
import os
import re
import signal
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, quote, urlsplit

from . import dashboard
from .agents import bookmarks, buddy, buddy_pipeline, proxycost
from .agents.isolation import prune_transcripts
from .harness import gitstate
from .bus import BusError, LocalBus, check_channel
from .collab import rooms
from .core import attachments, liveness
from .setup import config
from .embeddings import DEFAULT_MODEL, Embedder, EmbeddingUnavailable, LocalEmbedder, RemoteEmbedder
from .setup.projects import PROJECT_FILE, Project, ProjectError, UnknownProjectError, list_projects, load_project, update_project_settings
from .setup.settings import DIRECTORS
from .core.common import parse_ref

log = logging.getLogger("blast.server")

COMMIT_DRAFT_TIMEOUT = 30.0

DEFAULT_PORT = 8765
MAX_BODY_BYTES = 4 * 1024 * 1024
MAX_TEXTS = 512
LIVE_POLL_SECS = 0.5
LIVE_KEEPALIVE_SECS = 15.0
MODEL_WAIT_SECS = 120.0  # how long /embed waits for a model still loading
MAX_UPLOAD_BYTES = attachments.MAX_FILE_BYTES + 64 * 1024  # one file plus the multipart framing
_UPLOAD_PATH = re.compile(r"/api/refs/([^/]+)/upload")
_SVG_CSP = "default-src 'none'; style-src 'unsafe-inline'; sandbox"


def blast_home(override: Optional[str] = None) -> Path:
    """--home, else $BLAST_HOME, else ~/.blast (same rule as BlastEngine)."""
    home = override or os.environ.get("BLAST_HOME") or str(Path.home() / ".blast")
    return Path(home).expanduser().resolve()


class HTTPError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _multipart(content_type: str, body: bytes) -> Dict[str, Tuple[Optional[str], bytes]]:
    """multipart/form-data as {field: (filename or None, bytes)}. ``email`` parses each part's headers
    (from text, so a non-ASCII filename survives); the payload bytes are sliced out untouched."""
    parser = email.parser.Parser(policy=email.policy.HTTP)
    boundary = parser.parsestr(f"Content-Type: {content_type}\r\n\r\n").get_boundary()
    if not boundary:
        raise HTTPError(400, "multipart body without a boundary")
    delimiter = b"\r\n--" + boundary.encode("utf-8", errors="replace")
    chunks = (b"\r\n" + body).split(delimiter)
    fields: Dict[str, Tuple[Optional[str], bytes]] = {}
    for chunk in chunks[1:]:
        if chunk.startswith(b"--"):
            return fields
        head, sep, data = chunk.partition(b"\r\n\r\n")
        if not sep:
            break
        headers = parser.parsestr(head.decode("utf-8", errors="replace").lstrip() + "\r\n\r\n")
        name = headers.get_param("name", header="content-disposition")
        if name:
            fields[str(name)] = (headers.get_filename(), data)
    raise HTTPError(400, "malformed multipart body")


class BlastServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 128  # default 5 drops bursts of parallel agents (1s SYN retry)

    def __init__(self, address, embedder: Optional[Embedder], home: Path):
        self.embedder = embedder
        self.encode_lock = threading.Lock()  # one encode at a time on the model
        self.dim: Optional[int] = None
        self.model_state = "off" if embedder is None else "loading"  # -> ready | failed
        self.model_error: Optional[str] = None
        self.model_settled = threading.Event()  # set once state leaves "loading"
        if embedder is None:
            self.model_settled.set()
        self.home = home
        self.stopping = threading.Event()  # ends /api/live streams on shutdown
        self.scheduler: Optional[Any] = None  # blast.harness.scheduler.Scheduler, poked after our writes
        self.pinned: Dict[str, Any] = {}  # settings keys an explicit flag pins (in-process scheduler only)
        self.bus = LocalBus(home)
        self.buddy = buddy.BuddyRunner(home)
        self.draft_engine: Optional[Any] = None  # drafts commit messages (None: claude:haiku per request)
        self.next_engine: Optional[Any] = None  # light model that guesses a card's ``next`` from free text
        self.pipeline: Optional[Any] = None  # blast.pipeline.PipelineThread when run with --learn
        self._load_started = False
        super().__init__(address, _Handler)  # bind first: a busy port fails before the slow load

    def serve_forever(self, *args: Any, **kwargs: Any) -> None:
        if self.embedder is not None and not self._load_started:
            self._load_started = True
            threading.Thread(target=self._load_model, name="blast-model-load", daemon=True).start()
        super().serve_forever(*args, **kwargs)

    def _load_model(self) -> None:
        """Warm the embedder. A local model that fails to load stays failed; a remote
        one (--embed-url) is retried, since its server may simply not be up yet."""
        remote = isinstance(self.embedder, RemoteEmbedder)
        what = f"embed service {self.embedder.url}" if remote else "model"
        while not self.stopping.is_set():
            started = time.perf_counter()
            try:
                # model_id can itself fail (a RemoteEmbedder asks its server), so read it inside the try
                model = self.embedder.model_id
                what = f"embed service {self.embedder.url} (model {model})" if remote else f"model {model}"
                log.info("%s: %s ...", what, "connecting" if remote else "loading in the background")
                self.dim = int(self.embedder.encode(["warmup"]).shape[1])
            except Exception as e:  # EmbeddingUnavailable, or anything torch throws
                self.model_error = str(e)
                self.model_state = "failed"
                log.error("%s unavailable: %s (dashboard still serving)%s", what, e,
                          "; retrying in 5s" if remote else "")
                self.model_settled.set()  # /health reports 503 and /embed fails fast meanwhile
                if not remote:
                    return
                self.stopping.wait(5)
                continue
            self.model_error = None
            self.model_state = "ready"
            log.info("%s ready in %.1fs (dim=%d)", what, time.perf_counter() - started, self.dim)
            self.model_settled.set()
            return

    def wait_for_model(self, timeout: Optional[float] = None) -> bool:
        """Block until the model is loaded; False if it failed, is off, or timed out."""
        self.model_settled.wait(timeout)
        return self.model_state == "ready"

    def project(self, pid: Optional[str]) -> Project:
        """The named project, or the only one when none is named."""
        if pid:
            try:
                return load_project(self.home, pid)
            except UnknownProjectError as e:
                raise HTTPError(404, str(e))
            except ProjectError as e:
                raise HTTPError(400, str(e))
        projects = list_projects(self.home)
        if len(projects) == 1:
            return projects[0]
        if not projects:
            raise HTTPError(404, f"no projects in {self.home} (blast project init <id>)")
        raise HTTPError(400, "several projects: pass project=<id> (GET /api/projects lists them)")

    @property
    def url(self) -> str:
        host, port = self.server_address[:2]
        return f"http://{host}:{port}"

    def shutdown(self) -> None:
        self.stopping.set()
        super().shutdown()

    def server_close(self) -> None:
        self.stopping.set()
        self.buddy.shutdown()
        super().server_close()


def _spent_usd(t: Dict[str, Any]) -> float:
    """What the task's finished runs cost, from a dashboard task dict."""
    return sum(r["cost_usd"] for r in (t.get("runs") or []) if isinstance(r.get("cost_usd"), (int, float)))


def _budget_finding(t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Deterministic budget_high finding injected before Buddy LLM findings on each /api/state response.

    Trigger: task is not closed, has a cap, spent >= 80% of cap, and at least one item is unfinished.
    No ``timestamp``: avoids incrementing the unread badge on every poll."""
    cap = t.get("max_cost_usd")
    if not cap or t.get("run") == "closed":
        return None
    spent = _spent_usd(t)
    if spent < buddy_pipeline.BUDGET_SHARE * cap:
        return None
    n_open = sum(1 for item in (t.get("items") or []) if item.get("state") not in ("done", "dropped"))
    if not n_open:
        return None
    tid = t["id"]
    pct = round(100 * spent / cap, 1)
    return {
        "id": f"budget_high:{tid}:{cap:g}",
        "turn_id": f"budget_high:{tid}:{cap:g}",
        "kind": "budget_high",
        "source": "harness",
        "severity": "warn" if spent < cap else "problem",
        "title": f"预算已用 {pct}%：${spent:.2f} / ${cap:.2f}",
        "body": f"已花费 ${spent:.2f}，上限 ${cap:.2f}，尚有 {n_open} 个步骤未完成。",
        "spent_usd": round(spent, 4),
        "max_cost_usd": cap,
    }


class _Handler(BaseHTTPRequestHandler):
    server: BlastServer
    protocol_version = "HTTP/1.1"

    # -- plumbing -------------------------------------------------------------

    def _send(self, code: int, data: bytes, content_type: str, headers: Optional[Dict[str, str]] = None) -> None:
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code: int, body: Any) -> None:
        self._send(code, json.dumps(body).encode(), "application/json")

    def _body(self) -> Any:
        # Requiring a JSON content type means a cross-site page can't POST here
        # without a CORS preflight, which this server never approves.
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if ctype != "application/json":
            raise HTTPError(415, "Content-Type must be application/json")
        length = int(self.headers.get("Content-Length") or 0)
        if length > MAX_BODY_BYTES:
            raise HTTPError(413, f"body larger than {MAX_BODY_BYTES} bytes")
        try:
            return json.loads(self.rfile.read(length) or b"null")
        except json.JSONDecodeError:
            raise HTTPError(400, "invalid JSON")

    def _dispatch(self, routes: Dict[str, Callable[[], None]]) -> None:
        path = urlsplit(self.path).path
        route = routes.get(path)
        if route is None and path.startswith("/api/bus/"):
            route = routes.get("/api/bus/*")
        if route is None and path.startswith("/static/"):
            route = routes.get("/static/*")
        if route is None and _UPLOAD_PATH.fullmatch(path):
            route = routes.get("/api/refs/*/upload")
        try:
            if route is None:
                raise HTTPError(404, "not found")
            route()
        except HTTPError as e:
            self._json(e.code, {"error": str(e)})
        except Exception as e:  # keep serving other clients
            log.exception("%s %s failed", self.command, self.path)
            self._json(500, {"error": f"internal error: {e}"})

    def do_GET(self) -> None:
        self._dispatch({
            "/": self._ui,
            "/health": self._health,
            "/api/projects": self._projects,
            "/api/rooms": self._rooms,
            "/api/rooms/file": self._room_file,
            "/api/projects/config": self._project_config,
            "/api/projects/fleet": self._project_fleet,
            "/api/projects/sandbox": self._project_sandbox,
            "/api/projects/srt": self._project_srt,
            "/api/fleets": self._fleets,
            "/api/state": self._state,
            "/api/live": self._live,
            "/api/file": self._file,
            "/api/ref": self._ref,
            "/api/settings": self._settings,
            "/api/git": self._git,
            "/api/diff": self._diff,
            "/api/tasks/sidetask": self._sidetask_get,
            "/api/tasks/buddy": self._buddy_get,
            "/api/tasks/bookmarks": self._bookmarks_get,
            "/api/memories": self._memories,
            "/api/memories/staging": self._staging_list,
            "/api/memories/staging/item": self._staging_item,
            "/api/bus": self._bus_channels,
            "/api/bus/*": self._bus_stream,
            "/static/*": self._static,
        })

    def do_POST(self) -> None:
        self._dispatch({
            "/embed": self._embed,
            "/api/rooms": self._rooms,
            "/api/tasks/resolve": self._resolve,
            "/api/tasks/commit-draft": self._task_commit_draft,
            "/api/tasks/sidetask": self._task_buddy,
            "/api/tasks/buddy": self._task_buddy,
            "/api/tasks/bookmarks": self._bookmarks_post,
            "/api/tasks/declare": self._task_declare,
            "/api/tasks/commit": self._task_commit,
            "/api/tasks/merge": self._task_merge,
            "/api/tasks/config": self._task_config,
            "/api/projects/config": self._project_config_change,
            "/api/tasks/message": self._task_message,
            "/api/items/reply": lambda: self._item_action("reply"),
            "/api/items/preview": lambda: self._item_action("preview"),
            "/api/items/check": lambda: self._item_action("check"),
            "/api/tasks/todos": self._task_todos,
            "/api/items/report": lambda: self._item_action("report"),
            "/api/policy/decide": self._policy_decide,
            "/api/items/approve": lambda: self._item_action("approve"),
            "/api/items/resolve": lambda: self._item_action("resolve"),
            "/api/items/reject": lambda: self._item_action("reject"),
            "/api/items/retry": lambda: self._item_action("retry"),
            "/api/items/retry-comment": lambda: self._item_action("retry_comment"),
            "/api/items/drop": lambda: self._item_action("drop"),
            "/api/memories/retire": self._memories_retire,
            "/api/memories/replace": self._memories_replace,
            "/api/memories/staging/promote": lambda: self._staging_decide("promote"),
            "/api/memories/staging/drop": lambda: self._staging_decide("drop"),
            "/api/bus/*": self._bus_publish,
            "/api/refs/*/upload": self._ref_upload,
        })

    # the dashboard polls these every second; a successful one is not worth a log line
    _QUIET_PATHS = ("/api/state", "/api/live", "/api/projects", "/health")

    def log_message(self, fmt: str, *args: Any) -> None:
        if fmt == '"%s" %s %s' and len(args) == 3:  # an access line: request, status, size
            parts = str(args[0]).split()
            path = parts[1].split("?", 1)[0] if len(parts) > 1 else ""
            if parts and parts[0] == "GET" and path in self._QUIET_PATHS and str(args[1]).startswith(("2", "3")):
                return
        log.debug("%s %s", self.address_string(), fmt % args)

    # -- embeddings -----------------------------------------------------------

    def _health(self) -> None:
        srv = self.server
        info = {"blast_home": str(srv.home)}
        state = srv.model_state
        if state == "off":
            return self._json(503, {"status": "unavailable", "error": "server runs with --no-embed", **info})
        if state == "failed":
            return self._json(503, {"status": "failed", "error": srv.model_error, **info})
        # "loading" still answers 200, so clients pick this server and wait for
        # its load instead of each loading the model themselves.
        self._json(200, {"status": "ok" if state == "ready" else "loading",
                         "model": srv.embedder.model_id, "dim": srv.dim, **info})

    def _embed(self) -> None:
        srv = self.server
        body = self._body()
        texts = body.get("texts") if isinstance(body, dict) else None
        if not isinstance(texts, list) or not all(isinstance(t, str) for t in texts):
            raise HTTPError(400, 'expected {"texts": [string, ...]}')
        if len(texts) > MAX_TEXTS:
            raise HTTPError(413, f"at most {MAX_TEXTS} texts per request")
        if not srv.wait_for_model(MODEL_WAIT_SECS):
            if srv.model_state == "off":
                raise HTTPError(503, "no embedding model: server runs with --no-embed")
            if srv.model_state == "failed":
                raise HTTPError(503, f"model failed to load: {srv.model_error}")
            raise HTTPError(503, f"model still loading after {MODEL_WAIT_SECS:.0f}s")

        started = time.perf_counter()
        try:
            with srv.encode_lock:
                vecs = srv.embedder.encode(texts) if texts else []
        except EmbeddingUnavailable as e:
            raise HTTPError(503, str(e))
        log.debug("embedded %d text(s) in %.1f ms", len(texts), (time.perf_counter() - started) * 1e3)
        self._json(200, {
            "model": srv.embedder.model_id,
            "dim": srv.dim,
            "embeddings": [v.tolist() for v in vecs],
        })

    # -- dashboard ------------------------------------------------------------

    def _ui(self) -> None:
        self._send(200, dashboard.ui_html(), "text/html; charset=utf-8")

    def _static(self) -> None:
        asset = dashboard.static_asset(urlsplit(self.path).path[len("/static/"):])
        if asset is None:
            raise HTTPError(404, "not found")
        data, ctype = asset
        # The browser may keep its copy but asks every time whether it is still current (a 304
        # with no body), so an upgrade of blast never leaves it running old scripts.
        etag = '"%s"' % hashlib.sha1(data).hexdigest()[:20]
        headers = {"ETag": etag, "Cache-Control": "no-cache"}
        if etag in (self.headers.get("If-None-Match") or ""):
            self.send_response(304)
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            return
        self._send(200, data, ctype, headers)

    def _query(self, name: str) -> Optional[str]:
        vals = parse_qs(urlsplit(self.path).query).get(name)
        return vals[0] if vals else None

    def _rooms(self) -> None:
        from .collab import room_files

        body = self._body() if self.command == "POST" else {}
        if not isinstance(body, dict):
            raise HTTPError(400, "expected a JSON object")
        for field in ("project", "room", "action", "title", "purpose", "session", "name", "text", "task", "author"):
            if field in body and not isinstance(body[field], str):
                raise HTTPError(400, f"{field} must be a string")
        project = self.server.project(body.get("project") or self._query("project"))
        room = body.get("room") or self._query("room")
        session = body.get("session") or self.headers.get("X-Blast-Session") or self._query("session")
        try:
            if self.command == "GET":
                if not room:
                    return self._json(200, {"rooms": rooms.list_rooms(project)})
                result = rooms.show(project, room, session=session or "")
            elif body.get("action") == "create":
                tasks = body.get("tasks", [])
                draft = body.get("draft", False)
                if not isinstance(tasks, list) or not all(isinstance(t, str) for t in tasks):
                    raise HTTPError(400, "tasks must be a list of task IDs")
                if not isinstance(draft, bool):
                    raise HTTPError(400, "draft must be a boolean")
                result = rooms.create(project, body.get("title", ""), purpose=body.get("purpose", ""),
                                      tasks=tasks, draft=draft, author=body.get("author", "human"))
            elif not room:
                raise HTTPError(400, "missing room")
            elif body.get("action") == "share":
                import base64
                data = base64.b64decode(body.get("text", ""), validate=True)
                result = room_files.upload(project, room, body.get("name", ""), data, body.get("author", "human"))
            else:
                fields = {k: body[k] for k in ("name", "author", "task", "text") if k in body}
                result = rooms.act(project, room, body.get("action", ""), session=session or "", **fields)
            if session and self.command == "POST":
                result["me"] = rooms.show(project, result["id"], session=session)["me"]
        except (FileNotFoundError, KeyError) as exc:
            raise HTTPError(404, str(exc)) from exc
        except ValueError as exc:
            raise HTTPError(400, str(exc)) from exc
        self._json(200, result)

    def _room_file(self) -> None:
        from .collab import room_files

        project = self.server.project(self._query("project"))
        name = self._query("name") or ""
        try:
            data = room_files.read(project, self._query("room") or "", name)
        except FileNotFoundError as exc:
            raise HTTPError(404, "room or attachment not found") from exc
        except ValueError as exc:
            raise HTTPError(400, str(exc)) from exc
        self._send(200, data, "application/octet-stream", {
            "Content-Disposition": "attachment; filename*=UTF-8''" + quote(name, safe=""),
            "X-Content-Type-Options": "nosniff",
        })

    def _projects(self) -> None:
        out = []
        for p in list_projects(self.server.home):
            tasks, _ = dashboard.cached_fold(p)
            out.append(p.to_dict() | {"open_tasks": sum(1 for t in tasks if t["run"] != "closed")})
        self._json(200, {"projects": out})

    def _fleets(self) -> None:
        from .setup.fleet import list_fleets
        self._json(200, {"fleets": [f.to_dict() for f in list_fleets(self.server.home)]})

    def _project_fleet(self) -> None:
        from .setup.fleet import list_fleets, load_project_fleet
        p = self.server.project(self._query("project"))
        fleet = load_project_fleet(self.server.home, project=p)
        self._json(200, {
            "project": p.id,
            "fleet": fleet.to_dict(),
            "available_fleets": [f.name for f in list_fleets(self.server.home)],
        })

    def _project_sandbox(self) -> None:
        from .agents.sandbox_matrix import project_sandbox_matrix
        p = self.server.project(self._query("project"))
        self._json(200, project_sandbox_matrix(self.server.home, p))

    def _project_srt(self) -> None:
        from .agents.srt_toggle import srt_view
        p = self.server.project(self._query("project"))
        self._json(200, srt_view(self.server.home, p))

    def _project_config(self) -> None:
        p = self.server.project(self._query("project"))
        self._project_config_response(p)

    def _project_config_response(self, p: Project) -> None:
        self._json(200, {"project": p.id, "file": str(p.dir / PROJECT_FILE), "lang": p.lang,
                         "models": p.models, "efforts": p.efforts,
                         **({"fleet": p.fleet} if p.fleet else {}),
                         **({"max_running": p.max_running} if p.max_running is not None else {})})

    def _project_config_change(self) -> None:
        p = self.server.project(self._query("project"))
        body = self._body()
        if not isinstance(body, dict) or not body or body.keys() - {"lang", "models", "efforts", "max_running", "fleet", "srt"}:
            raise HTTPError(400, "expected lang, models, efforts, max_running, fleet or srt")
        if "models" in body and not isinstance(body["models"], dict):
            raise HTTPError(400, "expected lang or a models object")
        if "efforts" in body and not isinstance(body["efforts"], dict):
            raise HTTPError(400, "expected an efforts object")
        from .agents.srt_toggle import apply_srt, restore
        if "srt" in body and "fleet" in body:
            raise HTTPError(400, "save the fleet before changing srt")
        undo = []
        try:
            if "srt" in body:  # written first, so the models below are checked against it
                undo = apply_srt(self.server.home, p, body["srt"], body.get("models") or {})
            p = update_project_settings(self.server.home, p.id, lang=body.get("lang"),
                                        unset_lang="lang" in body and body["lang"] is None, models=body.get("models"),
                                        efforts=body.get("efforts"), max_running=body.get("max_running"),
                                        unset_max_running="max_running" in body and body["max_running"] is None,
                                        fleet=body.get("fleet"),
                                        unset_fleet="fleet" in body and body["fleet"] is None)
        except UnknownProjectError as e:
            restore(undo)
            raise HTTPError(404, str(e))
        except ValueError as e:
            restore(undo)
            raise HTTPError(400, str(e))
        if self.server.scheduler is not None:
            self.server.scheduler.poke()
        self._project_config_response(p)

    # -- long-term memory (docs/design/ltm-freshness.md) ----------------------

    def _memory_records(self, p: Project, eng: Any) -> Dict[str, Dict[str, Any]]:
        from .memory.freshness import records_for_project
        return {r["id"]: r for r in records_for_project(eng.active_memory_records(), p)}

    def _memories(self) -> None:
        from .core import BlastEngine
        from .memory.freshness import find_stale_memories
        p = self.server.project(self._query("project"))
        eng = BlastEngine(str(self.server.home), project=p.id)
        records = self._memory_records(p, eng)
        stale = {m["id"]: m for m in find_stale_memories(records.values(), p)}
        out = []
        for r in sorted(records.values(), key=lambda r: r.get("timestamp") or 0, reverse=True):
            source = (r.get("payload") or {}).get("source") or {}
            hit = stale.get(r["id"])
            out.append({
                "id": r["id"], "summary": r.get("summary", ""), "category": r.get("category"),
                "tags": r.get("tags") or [], "timestamp": r.get("timestamp"), "author": r.get("author"),
                "repo": r.get("repo"), "task": source.get("task") or r.get("task_id"),
                "commit": source.get("commit"),
                "stale": {"changed_paths": hit["changed_paths"], "commit": hit["commit"]} if hit else None,
            })
        self._json(200, {"project": p.id, "memories": out})

    def _memory_body(self) -> Tuple[Project, Dict[str, Any]]:
        p = self.server.project(self._query("project"))
        body = self._body()
        if not isinstance(body, dict):
            raise HTTPError(400, "expected a JSON object")
        return p, body

    def _memories_retire(self) -> None:
        from .core import BlastEngine
        p, body = self._memory_body()
        ids, reason = body.get("ids"), body.get("reason") or ""
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids) \
                or not isinstance(reason, str):
            raise HTTPError(400, 'expected {"ids": [string, ...], "reason": string}')
        eng = BlastEngine(str(self.server.home), project=p.id)
        records = self._memory_records(p, eng)
        retired, errors = [], {}
        for mid in dict.fromkeys(ids):
            if mid not in records:
                errors[mid] = f"no active memory {mid!r} in project {p.id!r}"
                continue
            try:
                eng.supersede_memory(mid, reason=reason, author="human")
                retired.append(mid)
            except ValueError as e:
                errors[mid] = str(e)
        self._json(200, {"retired": retired, "errors": errors})

    def _memories_replace(self) -> None:
        from .core import BlastEngine
        from .memory.freshness import existing_root, memory_source
        p, body = self._memory_body()
        mid, summary = body.get("id"), body.get("summary")
        if not isinstance(mid, str) or not isinstance(summary, str) or not summary.strip():
            raise HTTPError(400, 'expected {"id": string, "summary": non-empty string}')
        if self.server.embedder is None:
            raise HTTPError(503, "editing a memory needs the embedding model: server runs with --no-embed")
        eng = BlastEngine(str(self.server.home), embedder=_SharedEmbedder(self.server), project=p.id)
        old = self._memory_records(p, eng).get(mid)
        if old is None:
            raise HTTPError(404, f"no active memory {mid!r} in project {p.id!r}")
        old_source = (old.get("payload") or {}).get("source") or {}
        root = existing_root(old_source.get("repo"))
        source = memory_source(root, task=old_source.get("task") or old.get("task_id")) if root else None
        try:
            new_id = eng.replace_memory(mid, summary.strip(), author="human", source=source)
        except EmbeddingUnavailable as e:
            raise HTTPError(503, str(e))
        except ValueError as e:
            raise HTTPError(409, str(e))
        self._json(200, {"id": new_id, "replaced": mid})

    # -- staging audit by a person (docs/design/extract-pipeline.md) ----------

    def _staging(self, call: Callable[[], Dict[str, Any]]) -> None:
        from .memory import staging_review
        try:
            result = call()
        except staging_review.Invalid as e:
            raise HTTPError(400, str(e))
        except staging_review.Missing as e:
            raise HTTPError(404, str(e))
        except staging_review.Conflict as e:
            raise HTTPError(409, str(e))
        except EmbeddingUnavailable as e:
            raise HTTPError(503, str(e))
        self._json(200, result)

    def _staging_list(self) -> None:
        from .memory import staging_review
        p = self.server.project(self._query("project"))
        self._staging(lambda: staging_review.list_candidates(
            self.server.home, p.id, self._query("status") or "all", self._query("task")))

    def _staging_item(self) -> None:
        from .memory import staging_review
        p = self.server.project(self._query("project"))
        cid = self._query("id")
        if not cid:
            raise HTTPError(400, "missing id")
        self._staging(lambda: staging_review.candidate_detail(self.server.home, p.id, cid))

    def _staging_decide(self, action: str) -> None:
        from .core import BlastEngine
        from .memory import staging_review
        p, body = self._memory_body()
        fields = ("id", "status") + (("summary", "category", "index_line") if action == "promote" else ("reason",))
        if not all(isinstance(body.get(f), str) for f in fields):
            raise HTTPError(400, f"expected strings: {', '.join(fields)}")
        if action == "promote" and self.server.embedder is None:
            raise HTTPError(503, "promoting needs the embedding model: server runs with --no-embed")
        embedder = _SharedEmbedder(self.server) if self.server.embedder is not None else None
        eng = BlastEngine(str(self.server.home), embedder=embedder, project=p.id)
        self._staging(lambda: getattr(staging_review, action)(
            eng, body["id"], **{f: body[f] for f in fields[1:]}))

    def _state(self) -> None:
        srv = self.server
        pid = self._query("project")
        if not pid and not list_projects(srv.home):
            return self._json(200, {"project": None, "tasks": [], "files": {}})
        p = srv.project(pid)
        tasks, referenced = dashboard.cached_fold(p)
        # the file list without the files: a file's text is asked for when it is opened (/api/ref)
        files = dashboard.ref_listing(p, srv.home / "MEMORY.md", referenced)
        # what each role's "default" is on this server (the cached tasks are shared: copy, don't edit)
        sched = srv.scheduler
        specs = sched._specs_for(p.id) if hasattr(sched, "_specs_for") else getattr(sched, "specs", None)
        defaults = dashboard.model_defaults(specs) | p.models
        # scheduler: whether this server runs agents (Close asks the planner only then)
        tasks = [{**t, "model_defaults": defaults, "scheduler": sched is not None} for t in tasks]
        # read outside the fold cache: the Buddy thread changes without the board
        tasks = [{**t, "buddy_findings": [f for f in [_budget_finding(t)] if f] + buddy.open_findings(p, t["id"]),
                  "buddy_hint": buddy.next_hint(p, t["id"], t)} for t in tasks]
        meetings = rooms.task_cards(p)
        for t in tasks:  # a run in flight: what the proxy has seen it spend so far
            if t["id"] in meetings:
                t["rooms"] = meetings[t["id"]]
            run = t.get("active_run")
            lv = proxycost.live(srv.home, run, project=p.id) if run else None
            if lv:
                t["active_run"] = {**run, "live": lv}
                t["runs"] = [{**r, "live": lv} if r["started"] == run["started"] else r for r in t["runs"]]
        self._json(200, {"project": p.id, "tasks": tasks, "files": files})

    def _ref(self) -> None:
        """The text of one file in the state's file list (MEMORY.md, tasks/*/refs/*.md as refs/<task>/<name>, cross-project refs)."""
        srv = self.server
        p = srv.project(self._query("project"))
        _, referenced = dashboard.cached_fold(p)
        try:
            entry = dashboard.read_ref(p, srv.home / "MEMORY.md", referenced, self._query("key") or "")
        except dashboard.ProjectFileError as e:
            raise HTTPError(e.code, str(e))
        if entry is None:
            raise HTTPError(404, "not a listed file")
        self._json(200, entry)

    def _file(self) -> None:
        """One workspace file a task cites, read-only, from inside the project's roots; or a file of
        a task's refs/. Text is answered as JSON, images and binaries as their bytes."""
        p = self.server.project(self._query("project"))
        path = self._query("path") or ""
        if path.startswith("refs/"):  # a run's diff, an attached log/doc or an uploaded attachment
            try:
                target = dashboard.ref_file(p, path)
                kind, mime = attachments.classify(target)
                if kind == "text":
                    self._json(200, dashboard.read_ref_diff(p, path))
                else:
                    self._raw_file(target.name, kind, mime, dashboard.read_bytes_capped(target, path))
                return
            except dashboard.ProjectFileError as e:
                if e.code != 404 or path.endswith(".diff"):
                    raise HTTPError(e.code, str(e))
                # not in the task's refs: fall through to a workspace file literally named refs/…
        try:
            res = dashboard.read_project_file(p.roots, path)
        except dashboard.ProjectFileError as e:
            raise HTTPError(e.code, str(e))
        if "data" in res:
            self._raw_file(res["filename"], "image", res["mime_type"], res["data"])
        else:
            self._json(200, res)

    def _raw_file(self, name: str, kind: str, mime: str, data: bytes) -> None:
        headers = {"X-Content-Type-Options": "nosniff"}
        if kind != "image":  # never rendered in this origin
            mime = "application/octet-stream"
            headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(name, safe="")
        elif mime == "image/svg+xml":
            headers["Content-Security-Policy"] = _SVG_CSP
        self._send(200, data, mime, headers)

    # -- attachments ----------------------------------------------------------

    def _ref_upload(self) -> None:
        length = self.headers.get("Content-Length") or ""
        length = int(length) if length.isdigit() else None
        unread = length
        try:
            # multipart needs no CORS preflight (unlike the JSON type _body requires), so check Origin
            origin = self.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc.lower() != (self.headers.get("Host") or "").lower():
                raise HTTPError(403, "cross-origin upload refused")
            ctype = self.headers.get("Content-Type") or ""
            if ctype.split(";")[0].strip().lower() != "multipart/form-data":
                raise HTTPError(415, "Content-Type must be multipart/form-data")
            if length is None:
                raise HTTPError(411, "Content-Length is required")
            if length > MAX_UPLOAD_BYTES:
                raise HTTPError(413, f"attachments must be at most {attachments.MAX_FILE_BYTES} bytes")
            project = self.server.project(self._query("project"))
            task = _UPLOAD_PATH.fullmatch(urlsplit(self.path).path).group(1)
            try:
                known = project.board_file(task).is_file()
            except ValueError:
                known = False
            if not known:
                raise HTTPError(404, f"unknown task {task!r}")
            body = self.rfile.read(length)
            unread = 0
            fields = _multipart(ctype, body)
            name, data = fields.get("file", (None, b""))
            if name is None:
                raise HTTPError(400, 'expected a "file" field with a filename')
            if len(data) > attachments.MAX_FILE_BYTES:
                raise HTTPError(413, f"attachments must be at most {attachments.MAX_FILE_BYTES} bytes")
            description = fields.get("description", (None, b""))[1].decode("utf-8", errors="replace")
            try:
                saved = attachments.save(project.refs_dir(task), name, data, description)
            except ValueError as exc:
                raise HTTPError(400, str(exc)) from exc
        except HTTPError:
            if unread != 0:
                self._discard_body(unread)
            raise
        self._json(200, {"path": f"refs/{task}/{saved['filename']}", **saved})

    def _discard_body(self, length: Optional[int]) -> None:
        """After an early refusal: never let unread body bytes be parsed as the next request. The
        connection closes; a modest body is read first so the client can still get the answer."""
        self.close_connection = True
        left = min(length or 0, 2 * MAX_UPLOAD_BYTES)
        while left > 0:
            chunk = self.rfile.read(min(left, 64 * 1024))
            if not chunk:
                return
            left -= len(chunk)

    def _git(self) -> None:
        """A task's live git state (worktree or checkout), read-only, from inside the project's roots."""
        srv = self.server
        p = srv.project(self._query("project"))
        ident = self._query("task") or ""
        tasks, _ = dashboard.cached_fold(p)
        t = next((t for t in tasks if ident in (t["id"], t.get("label"))), None)
        if t is None:
            raise HTTPError(404, f"unknown task {ident!r}")
        self._json(200, gitstate.task_git_state(p.roots, t["id"], bool(t.get("worktree"))))

    def _diff(self) -> None:
        """A task's total diff, or one item's run diff, read from git and refs/ (see the module doc)."""
        srv = self.server
        p = srv.project(self._query("project"))
        ident, key = self._query("task") or "", self._query("item")
        tasks, _ = dashboard.cached_fold(p)
        t = next((t for t in tasks if ident in (t["id"], t.get("label"))), None)
        if t is None:
            raise HTTPError(404, f"unknown task {ident!r}")
        directors = set(t.get("director_roles") or DIRECTORS)
        items = [{"item": i["key"], "title": i["headline"], "files": len(g.get("files") or []),
                  "added": g.get("added", 0), "deleted": g.get("deleted", 0), "diff_ref": g.get("diff_ref"),
                  "shared": bool(g.get("shared")), "stat": g.get("stat")}
                 for i in t.get("items") or [] for g in [i.get("git") or {}]
                 if i.get("role") not in directors and g.get("diff_ref") and (len(g.get("files") or []) > 0 or g.get("added") or g.get("deleted"))]
        groups = {}
        for root in t.get("items") or []:
            if not root.get("review_steps") or not root.get("thread_git"):
                continue
            total = root["thread_git"]
            groups[root["key"]] = root["review_steps"]
            items.append({"item": root["key"], "title": root["headline"], "files": len(total["files"]),
                          "added": total["added"], "deleted": total["deleted"]})
        if key in groups:
            members = [i for i in items if i["item"] in groups[key]]
            try:
                patches = [dashboard.read_ref_diff(p, i["diff_ref"])["content"] for i in members]
            except dashboard.ProjectFileError as e:
                raise HTTPError(e.code, str(e))
            self._json(200, gitstate._diff_result(t["id"], "group", "\n".join(patches), item=key, items=items,
                                                  shared=any(i["shared"] for i in members)))
            return
        if key:
            it = next((i for i in items if i["item"] == key), None)
            if it is None:
                if not any(i["key"] == key for i in t.get("items") or []):
                    raise HTTPError(404, f"task {t['id']} has no item {key!r}")
                self._json(200, gitstate._diff_result(t["id"], "none", "", item=key, items=items))
                return
            try:
                text = dashboard.read_ref_diff(p, it["diff_ref"])["content"]
            except dashboard.ProjectFileError as e:
                raise HTTPError(e.code, str(e))
            self._json(200, gitstate._diff_result(t["id"], "run", text, item=key, items=items,
                                                  shared=it["shared"], stat=it["stat"], diff_ref=it["diff_ref"]))
            return
        if not t.get("worktree"):
            st = gitstate.task_git_state(p.roots, t["id"], False)
            self._json(200, gitstate._diff_result(t["id"], "none", "", items=items,
                                                  dirty=bool(st["dirty"]), uncommitted=len(st["files"]),
                                                  branch=st["branch"], head=st["head"]))
            return
        res = gitstate.task_diff(p.roots, t["id"], t.get("merge"))
        res["items"] = items
        self._json(200, res)

    def _live(self) -> None:
        """Push a refresh event whenever a task board of the project changes or a task directory appears."""
        project = self.server.project(self._query("project"))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.close_connection = True  # stream has no length; end it with the socket

        def stamp():
            return dashboard.fold_signature(project), buddy.signature(project), bookmarks.signature(project), rooms.signature(project)

        last, last_write = stamp(), time.monotonic()
        try:
            while not self.server.stopping.wait(LIVE_POLL_SECS):
                cur = stamp()
                if cur != last:
                    last = cur
                    self.wfile.write(b'data: {"type": "refresh"}\n\n')
                elif time.monotonic() - last_write >= LIVE_KEEPALIVE_SECS:
                    self.wfile.write(b": keepalive\n\n")  # notices closed tabs
                else:
                    continue
                self.wfile.flush()
                last_write = time.monotonic()
        except (BrokenPipeError, ConnectionResetError):
            pass

    # -- event bus ------------------------------------------------------------

    def _bus_channel(self) -> str:
        name = urlsplit(self.path).path[len("/api/bus/"):]
        try:
            return check_channel(name)
        except BusError as e:
            raise HTTPError(400, str(e))

    def _bus_channels(self) -> None:
        self._json(200, {"channels": self.server.bus.channels()})

    def _bus_publish(self) -> None:
        channel = self._bus_channel()
        body = self._body()
        if not isinstance(body, dict):
            raise HTTPError(400, 'expected {"type": str, "data"?: object, "source"?: str}')
        source = body.get("source")
        if source is not None and not isinstance(source, str):
            raise HTTPError(400, "source must be a string")
        try:
            ev = self.server.bus.publish(channel, body.get("type"), body.get("data"), source=source)
        except BusError as e:
            raise HTTPError(400, str(e))
        self._json(200, {"event": ev.to_dict()})

    def _bus_stream(self) -> None:
        """Server-sent events for one channel: the backlog after ``since``, then live ones."""
        srv = self.server
        bus = srv.bus
        channel = self._bus_channel()
        since = self._query("since") or self.headers.get("Last-Event-ID") or "end"
        try:
            pos = bus.head(channel) if since == "end" else int(since)
            types = self._query("types") or None
            follow = (self._query("follow") or "1") not in ("0", "false", "no")
            keepalive = min(60.0, max(0.5, float(self._query("keepalive") or LIVE_KEEPALIVE_SECS)))
            first, pos = bus.read(channel, pos, types)  # also validates since
        except ValueError as e:  # BusError, or since/keepalive not a number
            raise HTTPError(400, str(e))

        from .sse import encode
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        self.close_connection = True  # stream has no length; end it with the socket

        def send(events) -> None:
            for ev in events:
                self.wfile.write(encode(json.dumps(ev.to_dict(), ensure_ascii=False), event=ev.type,
                                        id=str(ev.id)))
            self.wfile.flush()

        try:
            send(first)
            last_write = time.monotonic()
            while follow and not srv.stopping.is_set():
                if bus.wait(channel, pos, min(LIVE_POLL_SECS, keepalive)):
                    events, pos = bus.read(channel, pos, types)
                    if events:
                        send(events)
                        last_write = time.monotonic()
                elif time.monotonic() - last_write >= keepalive:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    last_write = time.monotonic()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _task_body(self) -> "tuple[Dict[str, Any], Project]":
        body = self._body()
        if not isinstance(body, dict):
            raise HTTPError(400, "expected a JSON object")
        task = body.get("task")
        if not isinstance(task, str) or not task:
            raise HTTPError(400, "missing task")
        pid = body.get("project") or self._query("project")
        if pid is not None and not isinstance(pid, str):
            raise HTTPError(400, "project must be a string")
        p = self.server.project(pid)
        # Same rules as the CLI: an id, t12 / 12 / #12, or title words.
        try:
            tid = dashboard.find_task(p, task)
        except KeyError:
            raise HTTPError(404, f"unknown task {task} in project {p.id}")
        except LookupError as e:  # several titles match: the message lists each one
            raise HTTPError(400, str(e))
        return {**body, "task": tid}, p

    def _task_action(self, p: Project, fn: Callable[..., Dict[str, Any]], **kwargs: Any) -> None:
        try:
            entry = fn(p, **kwargs)
        except ValueError as e:
            raise HTTPError(400, str(e))
        log.info("%s %s:%s (record %s)", entry["action"], p.id, entry["task"], entry["id"])
        if self.server.scheduler is not None:
            self.server.scheduler.poke()
        self._json(200, {"status": "ok", "project": p.id, "entry": entry})

    def _settings(self) -> None:
        srv = self.server
        self._json(200, dashboard.settings_view(srv.home, srv.pinned if srv.scheduler is not None else None))

    def _task_config(self) -> None:
        b, p = self._task_body()
        kw: Dict[str, Any] = {k: b[k] for k in ("state", "max_cost_usd", "models", "director", "add_tags", "remove_tags") if k in b}
        if "max_attempts" in b:
            kw["max_attempts"] = b["max_attempts"]
        # a raised cap that leaves room resumes a BUDGET_LIMITED task and wakes its planner
        fn = dashboard.task_config
        if "max_cost_usd" in kw and "state" not in kw:
            tasks, _ = dashboard.cached_fold(p)
            t = next((t for t in tasks if t["id"] == b["task"]), None)
            cap = kw["max_cost_usd"]
            if (t and t.get("run") == "closed" and t.get("outcome") == "BUDGET_LIMITED"
                    and isinstance(cap, (int, float)) and cap > _spent_usd(t)):
                kw["state"] = "resume"
                if t.get("director") != "none" and not t.get("flow"):
                    fn = self._resume_and_wake
        self._task_action(p, fn, task=b["task"], author=str(b.get("author", "human")), **kw)

    def _resume_and_wake(self, p: Project, *, task: str, author: str, **kw: Any) -> Dict[str, Any]:
        """``task_config``, then a message turn. A resume alone leaves the planner asleep: the board holds
        nothing it has not seen, or it already reached its wake cap. A message turn passes both."""
        from .core import BlastEngine
        entry = dashboard.task_config(p, task=task, author=author, **kw)
        try:
            BlastEngine(str(self.server.home), project=p.id).message_planner(
                task, f"预算上限已提高到 ${kw['max_cost_usd']:g}，任务已恢复，请继续执行未完成的工作。", author=author)
        except ValueError as e:  # the resume is already written
            log.warning("resumed %s:%s but could not wake its planner: %s", p.id, task, e)
        return entry

    def _task_message(self) -> None:
        """A person's message to the task's planner: the same engine call and refusals as blast bb msg."""
        from .core import BlastEngine, TaskClosedError
        from .core.items import ItemRejected
        b, p = self._task_body()
        text = b.get("text")
        if not text or isinstance(text, str) and not text.strip():
            raise HTTPError(400, "missing text")
        if not isinstance(text, (str, dict)):
            raise HTTPError(400, "text must be a string or {title, points}")
        if b.get("fresh") is not None and not isinstance(b["fresh"], bool):
            raise HTTPError(400, "fresh must be true or false")
        if b.get("decision") is not None and not isinstance(b["decision"], bool):
            raise HTTPError(400, "decision must be true or false")
        refs = b.get("refs")
        if refs is not None and not isinstance(refs, list):
            raise HTTPError(400, "refs must be a list")
        if b.get("side") not in (None, "close"):
            raise HTTPError(400, "side must be 'close'")
        reply_to = self._reply_to(b)
        author = str(b.get("author") or "human")
        eng = BlastEngine(str(self.server.home), project=p.id)
        try:
            eid = eng.message_planner(b["task"], text, author=author, fresh=bool(b.get("fresh")), side=b.get("side"),
                                      decision=bool(b.get("decision")), reply_to=reply_to, **self._topic(b),
                                      refs=[parse_ref(r) if isinstance(r, str) else r for r in refs or []])
        except (TaskClosedError, ItemRejected) as e:
            self._json(409, {"status": "refused", "error": str(e)})
            return
        except (ValueError, KeyError) as e:
            raise HTTPError(400, str(e))
        # A concurrent message can be newer. Match the id returned by the locked append.
        key = next(r["key"] for r in reversed(eng.get_blackboard_state(b["task"])["entries"]) if r["id"] == eid)
        log.info("message %s:%s/%s (record %s)", p.id, b["task"], key, eid)
        if self.server.scheduler is not None:
            self.server.scheduler.poke()
        self._json(200, {"status": "ok", "project": p.id, "id": eid, "item": key})

    @staticmethod
    def _topic(body: Dict[str, Any]) -> Dict[str, str]:
        fields = {}
        for name in ("conversation_id", "anchor_item"):
            value = body.get(name)
            if value is not None:
                if not isinstance(value, str) or not value.strip() or len(value) > 256 or not value.isprintable():
                    raise HTTPError(400, f"invalid {name}")
                fields[name] = value
        return fields

    @staticmethod
    def _reply_to(b: Dict[str, Any]) -> Optional[str]:
        """The optional ``reply_to`` of a person's message: the id of the record it replies to."""
        v = b.get("reply_to")
        if v is not None and not (isinstance(v, str) and v.strip()):
            raise HTTPError(400, "reply_to must be a record id")
        return v

    def _resolve(self) -> None:
        b, p = self._task_body()
        self._task_action(
            p, dashboard.resolve_task, task=b["task"],
            outcome=b.get("outcome", "RESOLVED"),
            summary=b.get("summary"), author=str(b.get("author", "human")),
        )

    def _task_commit_draft(self) -> None:
        """Draft a commit message for the commit drawer; read-only (the cost only goes to the log)."""
        b, p = self._task_body()
        engine = self.server.draft_engine
        if engine is None:  # one per request: last_cost is per engine
            from .pipeline.engines import ClaudeCLIEngine
            engine = ClaudeCLIEngine(model="haiku", timeout=COMMIT_DRAFT_TIMEOUT)
        try:
            res = dashboard.commit_draft_action(p, b["task"], engine=engine)
        except ValueError as e:
            raise HTTPError(400, str(e))
        log.info("commit draft %s:%s source=%s cost=$%.5f%s", p.id, b["task"], res["source"],
                 getattr(engine, "last_cost", 0.0), f" error: {res['error']}" if res.get("error") else "")
        self._json(200, {"status": "ok", "project": p.id, **res})

    def _buddy_tid(self, p: Project, task: Any) -> str:
        try:
            return buddy.buddy_task_id(p, str(task or ""))
        except KeyError as e:
            raise HTTPError(404, str(e))

    def _buddy_get(self) -> None:
        p = self.server.project(self._query("project"))
        tid = self._buddy_tid(p, self._query("task"))
        turns = buddy.buddy_turns(p, tid)
        seq = next((t["board_seq"] for t in reversed(turns) if t.get("board_seq") is not None), None)
        self._json(200, {"project": p.id, "task": tid, "turns": turns, "board_seq": seq,
                         "running": self.server.buddy.running(p, tid)})

    def _bookmarks_get(self) -> None:
        p = self.server.project(self._query("project"))
        if self._query("scope") == "project":
            self._json(200, {"bookmarks": bookmarks.project_bookmarks(p)})
            return
        tid = self._buddy_tid(p, self._query("task"))
        turns = bookmarks.list_bookmarks(p, tid)
        self._json(200, {"turns": turns, "count": len(turns)})

    def _bookmarks_post(self) -> None:
        """Bookmark (``on`` true) or unbookmark one turn (``turn_id``: ``buddy:<id>`` / ``answer:<id>`` / ``planner:<key>``)."""
        b = self._body()
        if not isinstance(b, dict):
            raise HTTPError(400, "expected a JSON object")
        p = self.server.project(b.get("project") or self._query("project"))
        tid = self._buddy_tid(p, b.get("task"))
        turn_id = b.get("turn_id")
        if not bookmarks.valid_turn_id(turn_id):
            raise HTTPError(400, "turn_id must be buddy:<id>, answer:<id> or planner:<item key>")
        on = bool(b.get("on", True))
        bookmarks.set_bookmark(p, tid, str(turn_id), on)
        self._json(200, {"status": "ok", "bookmarked": on, "count": len(bookmarks.list_bookmarks(p, tid))})

    def _sidetask_get(self) -> None:
        """The old side view: the chat turns only."""
        p = self.server.project(self._query("project"))
        tid = self._buddy_tid(p, self._query("task"))
        self._json(200, {"project": p.id, "task": tid,
                         "turns": [t for t in buddy.buddy_turns(p, tid) if t["kind"] == "chat"]})

    def _task_buddy(self) -> None:
        """A task's Buddy thread: action=chat (default; appended to buddy.jsonl), clear, dismiss (the
        finding of ``turn_id``, also on a closed task) or check (one background turn of ``mode``, now).
        POST /api/tasks/sidetask is the same call (its ``mode`` and ``history`` are ignored)."""
        b = self._body()
        if not isinstance(b, dict):
            raise HTTPError(400, "expected a JSON object")
        action = b.get("action") or "chat"
        if action not in ("chat", "clear", "dismiss", "check"):
            raise HTTPError(400, "action must be chat, clear, dismiss or check")
        p = self.server.project(b.get("project") or self._query("project"))
        tid = self._buddy_tid(p, b.get("task"))
        if action == "clear":
            self.server.buddy.clear(p, tid)
            self._json(200, {"status": "ok", "project": p.id})
        elif action == "dismiss":
            self._buddy_dismiss(p, tid, b.get("turn_id"))
        elif action == "check":
            self._buddy_check(p, tid, "inspect" if b.get("mode") is None else b["mode"])
        else:
            try:
                if b.get("fresh") is not None and not isinstance(b["fresh"], bool):
                    raise HTTPError(400, "fresh must be true or false")
                opts = self._topic(b)
                turn = self.server.buddy.chat(p, tid, b.get("question"), b.get("target"),
                                              **opts, **({"fresh": True} if b.get("fresh") else {}))
            except ValueError as e:
                raise HTTPError(400, str(e))
            except buddy.BuddyError as e:
                raise HTTPError(502, str(e))
            log.info("buddy %s:%s cost=$%.5f", p.id, tid, turn["cost_usd"])
            self._json(200, {"status": "ok", "project": p.id, **turn})

    def _buddy_dismiss(self, p: Project, tid: str, turn_id: Any) -> None:
        if not isinstance(turn_id, str) or not turn_id:
            raise HTTPError(400, "missing turn_id")
        try:
            record = buddy.dismiss_finding(p, tid, turn_id)
        except ValueError as e:
            raise HTTPError(400, str(e))
        self._json(200, {"status": "ok", "project": p.id, "dismissed": record is not None})

    def _buddy_check(self, p: Project, tid: str, mode: Any) -> None:
        if not isinstance(mode, str) or mode not in buddy.MODE_KINDS:
            raise HTTPError(400, f"mode must be one of {', '.join(buddy.MODE_KINDS)}")
        try:
            outcome = self.server.buddy.patrol(p, tid, mode)
        except buddy.BuddyError as e:
            raise HTTPError(502, str(e))
        if outcome == "busy":
            raise HTTPError(409, "another Buddy turn or an agent run holds the task; try again later")
        if outcome == "failed":
            raise HTTPError(502, "the Buddy turn failed; nothing was written")
        turn = buddy.buddy_turns(p, tid)[-1] if outcome == "done" else None
        self._json(200, {"status": "ok", "project": p.id, "outcome": outcome, "turn": turn})

    def _task_declare(self) -> None:
        """A new draft task with its own worktree (a Buddy ``task`` proposal): ``declare_task``."""
        from .core import BlastEngine
        b = self._body()
        if not isinstance(b, dict):
            raise HTTPError(400, "expected a JSON object")
        pid = b.get("project") or self._query("project")
        if pid is not None and not isinstance(pid, str):
            raise HTTPError(400, "project must be a string")
        p = self.server.project(pid)
        title, goal = b.get("title"), b.get("goal")
        if not isinstance(title, str) or not title.strip():
            raise HTTPError(400, "missing title")
        if goal is not None and not isinstance(goal, str):
            raise HTTPError(400, "goal must be a string")
        for name in ("constraints", "refs"):
            if b.get(name) is not None and not isinstance(b[name], list):
                raise HTTPError(400, f"{name} must be a list")
        eng = BlastEngine(str(self.server.home), project=p.id)
        # as ``blast task declare`` by default: a worktree only where the root is a git work tree
        from .harness.worktree import is_git_worktree
        roots = list(p.roots)
        try:
            eid = eng.declare_task(None, title, goal=goal or "", constraints=b.get("constraints"),
                                   refs=[parse_ref(r) if isinstance(r, str) else r for r in b.get("refs") or []],
                                   author=str(b.get("author") or "human"),
                                   worktree=bool(roots) and is_git_worktree(roots[0]), run="draft")
        except (ValueError, TypeError, KeyError) as e:
            raise HTTPError(400, str(e))
        tid = eid.split("#")[0]
        log.info("declare %s:%s (record %s)", p.id, tid, eid)
        self._json(200, {"status": "ok", "project": p.id, "task": tid})

    def _task_commit(self) -> None:
        b, p = self._task_body()
        try:
            rec = dashboard.commit_task_action(
                p, task=b["task"], message=str(b.get("message") or ""),
                author=str(b.get("author", "human")),
            )
        except ValueError as e:
            raise HTTPError(400, str(e))
        log.info("commit %s:%s -> %s", p.id, b["task"], rec["commit"][:10])
        self._json(200, {"status": "ok", "project": p.id, **rec})

    def _task_merge(self) -> None:
        b, p = self._task_body()
        try:
            rec = dashboard.merge_task_action(
                p, task=b["task"], message=str(b.get("message") or ""),
                keep_worktree=bool(b.get("keep_worktree", False)),
                author=str(b.get("author", "human")),
            )
        except ValueError as e:
            raise HTTPError(400, str(e))
        log.info("merge %s:%s -> %s", p.id, b["task"], rec["commit"][:10])
        self._json(200, {"status": "ok", "project": p.id, **rec})

    def _policy_decide(self) -> None:
        from .core import BlastEngine
        from .core.permissions import decide
        body, project = self._task_body()
        eng = BlastEngine(str(self.server.home), project=project.id)
        try:
            event = decide(eng, body["task"], body.get("request"), body.get("decision"))
        except ValueError as exc:
            raise HTTPError(409, str(exc))
        self._json(200, {"status": "ok", "entry": event})

    def _item_action(self, action: str) -> None:
        """A person's item action: the same engine calls and refusals as the blast bb command."""
        from .agents.traits import default_role_traits
        from .cli.views import _item_hint, next_step
        from .core import BlastEngine, TaskClosedError
        from .core.common import summary_text
        from .core.items import HUMAN_ROLE, ItemRejected, approval_values, items_of
        b, p = self._task_body()
        key = b.get("item")
        if not isinstance(key, str) or not key:
            raise HTTPError(400, "missing item")
        author = str(b.get("author") or "human")

        def text(name: str, need: bool) -> Any:
            v = b.get(name)
            if name == "summary" and isinstance(v, dict):  # {"title", "points"}: the engine validates it
                if need and not str(v.get("title") or "").strip():
                    raise HTTPError(400, f"{action} needs a summary title")
                return v
            if v is not None and not isinstance(v, str):
                raise HTTPError(400, f"{name} must be a string")
            v = (v or "").strip()
            if need and not v:
                raise HTTPError(400, f"{action} needs {name}")
            return v

        eng = BlastEngine(str(self.server.home), project=p.id)
        fleet_roles = eng.fleet().role_traits()
        tid = b["task"]
        checked: Dict[str, Any] = {}
        try:
            if action == "preview":
                from .cli.comm import item_preview
                self._json(200, item_preview(eng, tid, key, cwd=b.get("cwd"), registered_only=True))
                return
            if action == "check":
                form = b.get("form")
                if not isinstance(form, dict) or not form:
                    raise HTTPError(400, "form must be a non-empty object {field: value}")
                checked = eng.check_human_item(tid, key, form, roles=fleet_roles, author=author)
                eid = checked.get("report_id")
            elif action == "reply":
                if b.get("fresh") is not None and not isinstance(b["fresh"], bool):
                    raise HTTPError(400, "fresh must be true or false")
                if b.get("open") is not None and not isinstance(b["open"], bool):
                    raise HTTPError(400, "open must be true or false")
                # open: a comment on a thread root (an item that waits for a person): the item keeps waiting.
                # Older engines take no `open` (they keep a question open on their own).
                extra = {"open": True} if b.get("open") and "open" in inspect.signature(eng.reply_task).parameters else {}
                mode = b.get("mode")
                if mode is not None and mode not in ("comment", "reject"):
                    raise HTTPError(400, "mode must be comment or reject")
                if mode and "mode" in inspect.signature(eng.reply_task).parameters:
                    extra["mode"] = mode
                reply_to = self._reply_to(b)
                if reply_to:
                    extra["reply_to"] = reply_to
                extra.update(self._topic(b))
                eid = eng.reply_task(tid, text("summary", True), author=author, item=key,
                                     fresh=bool(b.get("fresh")), roles=fleet_roles, **extra)
            elif action == "report":
                # the one form submit: a person fills (or declines) the item's form (docs/design/work-item-forms.md §3.4)
                declined = b.get("declined")
                if declined is not None and not isinstance(declined, bool):
                    raise HTTPError(400, "declined must be true or false")
                declined = bool(declined)
                form = b.get("form")
                if form is not None and not isinstance(form, dict):
                    raise HTTPError(400, "form must be an object {field: value}")
                nxt = b.get("next")
                if nxt is not None and not isinstance(nxt, (str, list)):
                    raise HTTPError(400, "next must be a key, a list of keys or done")
                form = {} if declined else dict(form or {})
                summary = text("summary", False)
                if not summary:
                    if declined:
                        summary = "Declined"
                    else:
                        raise HTTPError(400, "report needs a summary")
                if nxt is None and not declined:  # free text and no next: one light guess, empty when unsure
                    from .core.nextguess import candidates, guess_next
                    task = eng.get_blackboard_state()["tasks"][tid]
                    cur = items_of(task["entries"]).get(key)
                    if cur is not None and cur.role == HUMAN_ROLE and not cur.next:
                        nxt = guess_next(self.server.next_engine, summary_text(summary) if isinstance(summary, dict)
                                         else summary, candidates(task, key))
                eid = eng.report_item(tid, key, summary, roles=fleet_roles, author=author,
                                      form=form or None, next_=nxt, declined=declined)
            elif action == "reject":
                eid = eng.reply_task(tid, text("reason", True), author=author, item=key, reject=True)
            elif action in ("approve", "resolve"):
                # no APPROVE / RESOLVE records: a person closes a ``human`` item with a REPORT (§3.4)
                it = items_of(eng.get_blackboard_state()["tasks"][tid]["entries"]).get(key)
                if it is None or it.role != HUMAN_ROLE:
                    raise HTTPError(409, f"item {key!r} is no question for a person: nothing to {action}")
                form = approval_values(it, eng.fleet().templates()) if action == "approve" else None
                note = text("note", False)
                eid = eng.report_item(tid, key, note or ("approved" if action == "approve" else "resolved"),
                                      roles=fleet_roles, author=author, form=form)
            elif action == "retry_comment":
                retry = getattr(eng, "retry_comment_turn", None)
                if retry is None:
                    raise HTTPError(501, "this engine cannot retry a comment turn yet")
                eid = retry(tid, key, author=author)
            elif action == "retry":
                pins = b.get("pins", [])
                if not isinstance(pins, list) or not all(isinstance(pin, str) for pin in pins):
                    raise HTTPError(400, "pins must be a list of task files")
                eid = eng.retry_item(tid, key, author=author, prompt=text("note", False) or None,
                                     pins=pins, human=True)
            else:
                eid = eng.drop_items(tid, [key], text("reason", True), author=author)
        except (TaskClosedError, ItemRejected) as e:
            nxt = None
            try:
                tasks = eng.get_blackboard_state()["tasks"]
                nxt = next_step(tasks[tid], tasks, key)
            except Exception:  # noqa: BLE001
                pass
            self._json(409, {"status": "refused", "error": str(e), "next": nxt})
            return
        except (ValueError, KeyError) as e:
            raise HTTPError(400, str(e))
        t = eng.get_blackboard_state()["tasks"][tid]
        rec = next((e for e in reversed(t["entries"]) if e.get("id") == eid), None) if eid else None
        if action == "reply" and rec and rec.get("action") == "ITEM":
            key = checked["item"] = rec["key"]
        try:
            nxt = _item_hint(t, key)
        except Exception:  # noqa: BLE001
            nxt = None
        log.info("%s %s:%s/%s (record %s)", action, p.id, tid, key, eid)
        if self.server.scheduler is not None:
            self.server.scheduler.poke()
        self._json(200, {"status": "ok", "project": p.id, "id": eid, "entry": rec, "next": nxt, **checked})

    def _task_todos(self) -> None:
        """A person's to-dos for a task (a Buddy proposal or the quick-add line): ``upsert_human_todos``."""
        from .core import BlastEngine, TaskClosedError
        from .core.items import ItemRejected
        b, p = self._task_body()
        title = b.get("title")
        if title is not None and not isinstance(title, str):
            raise HTTPError(400, "title must be a string")
        eng = BlastEngine(str(self.server.home), project=p.id)
        try:
            res = eng.upsert_human_todos(b["task"], (title or "").strip() or "待办清单", b.get("todos"),
                                         roles=eng.fleet().role_traits(), author=str(b.get("author") or "human"))
        except (TaskClosedError, ItemRejected) as e:
            self._json(409, {"status": "refused", "error": str(e)})
            return
        except (ValueError, KeyError) as e:
            raise HTTPError(400, str(e))
        log.info("todos %s:%s/%s", p.id, b["task"], res["key"])
        if self.server.scheduler is not None:
            self.server.scheduler.poke()
        self._json(200, {"status": "ok", "project": p.id, **res})


def lan_address() -> Optional[str]:
    """This machine's address on the local network (no packets are sent)."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))  # any non-local address: picks the LAN interface
            ip = s.getsockname()[0]
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


def make_server(
    embedder: Optional[Embedder],
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    home: Optional[Path] = None,
) -> BlastServer:
    """embedder=None serves the dashboard only (/embed and /health return 503)."""
    return BlastServer((host, port), embedder, home or blast_home())


class _SharedEmbedder:
    """The server's model for in-process users (the pipeline's memory writes): waits for
    the background load and takes the same one-encode-at-a-time lock as /embed."""

    def __init__(self, server: BlastServer):
        self.server = server

    @property
    def model_id(self) -> str:
        return self.server.embedder.model_id

    def encode(self, texts):
        if not self.server.wait_for_model(MODEL_WAIT_SECS):
            raise EmbeddingUnavailable(self.server.model_error or "embedding model not ready")
        with self.server.encode_lock:
            return self.server.embedder.encode(texts)


def start_pipeline(server: BlastServer, gate: Optional[str] = None, writer: Optional[str] = None,
                   dry_run: Optional[str] = None) -> Any:
    """Run blast.pipeline on the server's bus in a thread; stopped by the caller on shutdown."""
    from .pipeline import Pipeline, PipelineThread, build_pipeline

    embedder = _SharedEmbedder(server) if server.embedder is not None else None
    pipe: Pipeline = build_pipeline(server.home, bus=server.bus, gate=gate, writer=writer, embedder=embedder,
                                    dry_run=dry_run)
    server.pipeline = PipelineThread(pipe).start()
    log.info("pipeline: following bus channel %r (gate %s, writer %s) -> %s", pipe.source,
             pipe.gate.engine.name, pipe.writer.engine.name, dry_run or "long-term memory")
    return server.pipeline


# the flags that pin a settings key: key -> the argparse attribute
FLAG_ATTRS = {k.key: k.flag[2:].replace("-", "_") for k in config.KEYS.values() if k.flag}


def pinned_flags(args: argparse.Namespace) -> Dict[str, Any]:
    """key -> value of the settings keys an explicit flag sets (a flag left out is None: not pinned)."""
    return {key: getattr(args, attr) for key, attr in FLAG_ATTRS.items() if getattr(args, attr, None) is not None}


def _with_roles_env(env: Any, roles: List[str], name: str) -> Any:
    return lambda ctx: {**env(ctx), name: ",".join(roles)}


def agent_specs(args: argparse.Namespace, cfg: Optional[Dict[str, Any]] = None, *,
                home: Optional[Path] = None, fleet: Any = None) -> List[Any]:
    """The roles the server runs for ``fleet`` (default: built-in ``coding``; ``--no-implementer``
    leaves out writing roles), unless ``--no-agents``. A value is the default, over it ``cfg``
    (the settings.json contents), over it an explicit flag."""
    if args.no_agents:
        return []
    from .agents.roles import specs_for_fleet
    from .setup.fleet import builtin_coding_fleet

    target_fleet = fleet if fleet is not None else builtin_coding_fleet()
    return specs_for_fleet(
        target_fleet,
        cfg=cfg,
        pinned=pinned_flags(args),
        home=home,
        exclude_writes=getattr(args, "no_implementer", False),
    )


def project_spec_resolver(args: argparse.Namespace, home: Path) -> Callable[[str, Any], Dict[str, Any]]:
    """Resolve ``(project_id, fleet) -> {role: RoleSpec}`` using the task fleet and latest settings."""

    def resolve(project_id: str, fleet: Any) -> Dict[str, Any]:
        cfg = config.read_config(home)
        return {s.name: s for s in agent_specs(args, cfg, home=home, fleet=fleet)}

    return resolve


def read_only_rows(args: argparse.Namespace) -> List[Dict[str, Any]]:
    """The server's own startup-fixed values and the environment it reads, for the settings page."""
    env = os.environ.get

    def row(key: str, label: str, value: Any, source: str, hint: str = "") -> Dict[str, Any]:
        return {"key": key, "label": label, "value": value, "source": source, "editable": False,
                "effect": config.EFFECT_RESTART, "hint": hint}
    rows = [
        row("server.host", "host", args.host, "flag"), row("server.port", "port", args.port, "flag"),
        row("server.learn", "learn (--learn)", bool(args.learn), "flag"),
        row("server.next_guess", "next guess engine", None if args.no_next_guess else args.next_guess, "flag"),
        row("server.embed_model", "embedding model", args.model, "flag"),
        row("server.embed_url", "embedding url", args.embed_url, "flag"),
        row("server.no_buddy", "buddy pipeline off (--no-buddy)", bool(args.no_buddy), "flag"),
        row("server.buddy_gate", "buddy gate engine", args.buddy_gate, "flag"),
        row("server.no_implementer", "implementer off (--no-implementer)", bool(args.no_implementer), "flag"),
    ]
    for name in ("BLAST_HOME", "BLAST_FLOWS", "BLAST_BUS_URL", "BLAST_NO_CAPTURE", "BLAST_CAPTURE",
                 "BLAST_LLM_BASE_URL"):
        rows.append(row(f"env.{name}", name, env(name), "env", "set in the environment of the server"))
    return rows


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (default: localhost only; 0.0.0.0 = reachable on your local network)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--home", help="blast home (default: $BLAST_HOME or ~/.blast)")
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--no-embed", action="store_true", help="don't load a model; dashboard only")
    parser.add_argument("--embed-url", metavar="URL",
                        help="don't load a model here; forward /embed to another blast-server that has one")
    parser.add_argument("-v", "--verbose", action="store_true", help="log every request")
    parser.add_argument("--no-agents", action="store_true",
                        help="run no agents (planner, explorer, reviewer): dashboard and embeddings only")
    parser.add_argument("--reviewer-model", default=None, help="model for reviewer rounds when the item names none: haiku, sonnet, opus, codex or copilot[:<model>] (default: settings.json, else opus)")
    parser.add_argument("--reviewer-timeout", type=float, default=None, help="seconds per round (default: settings.json, else 600)")
    parser.add_argument("--planner-model", default=None, help="model for planner runs: haiku, sonnet, opus or codex (default: settings.json, else opus)")
    parser.add_argument("--planner-timeout", type=float, default=None, help="seconds per run (default: settings.json, else 600)")
    parser.add_argument("--explorer-model", default=None,
                        help="model for explorer turns when the item names none (default: settings.json, else sonnet)")
    parser.add_argument("--explorer-timeout", type=float, default=None, help="seconds per turn (default: settings.json, else 900)")
    parser.add_argument("--explorer-max", type=int, default=None, help="explorer turns per project at a time (default: settings.json, else 2)")
    parser.add_argument("--implementer", action="store_true",
                        help="accepted for older launch commands; the implementer runs by default")
    parser.add_argument("--no-implementer", action="store_true",
                        help="do not run the implementer (it edits the project's working tree, never commits, "
                             "one item at a time per tree)")
    parser.add_argument("--implementer-model", default=None,
                        help="model for implementer items when the item names none (default: settings.json, else sonnet)")
    parser.add_argument("--implementer-timeout", type=float, default=None,
                        help="seconds per implementer item (default: settings.json, else 1800)")
    parser.add_argument("--implementer-max", type=int, default=None,
                        help="implementer runs per project at a time across worktrees (default: settings.json, else 2); one per working tree "
                             "regardless, so tasks without --worktree still write one at a time")
    parser.add_argument("--learn", action="store_true",
                        help="follow the bus's extract channel: gate each agent turn with a light model, "
                             "write long-term memories for the kept ones (blast/pipeline)")
    parser.add_argument("--board-audit", action="store_true",
                        help="review new task board records with models, silently (the audit pipeline; results "
                             "in pipelines-state/audit/results/). Spends on models. Not `blast mem audit`")
    parser.add_argument("--next-guess", default="claude:haiku",
                        help="engine that guesses a card's next from a person's free text (default claude:haiku)")
    parser.add_argument("--no-buddy", action="store_true",
                        help="don't run Buddy's background pipeline (summaries, inspections, document upkeep)")
    parser.add_argument("--buddy-gate", default=buddy_pipeline.DEFAULT_GATE,
                        help="engine that gates the Buddy pipeline's signals, or 'rules' (no model; "
                             "default claude:haiku)")
    parser.add_argument("--no-next-guess", action="store_true", help="never guess: free text leaves next empty")
    parser.add_argument("--learn-gate", default=None, help="gate engine (default: the ltm skill's, claude:haiku)")
    parser.add_argument("--learn-writer", default=None, help="writer engine (default: the ltm skill's, claude:sonnet)")
    parser.add_argument("--learn-dry-run", metavar="FILE",
                        help="append the pipeline's memories to FILE instead of long-term memory")
    return parser


def main(argv=None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    home = blast_home(args.home)
    try:
        cfg = config.checked_config(home)
    except ValueError as error:
        parser.error(str(error))

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    # blast.agents lines carry cost_usd as a structured field; give them their own handler
    # so the format can render it.  propagate=False avoids a duplicate from the root handler.
    agents_handler = logging.StreamHandler()
    agents_handler.setFormatter(logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s %(role)s %(topic)s %(message)s  cost=%(cost_usd)s elapsed=%(elapsed)s"
    ))
    agents_log = logging.getLogger("blast.agents")
    agents_log.addHandler(agents_handler)
    agents_log.propagate = False
    if args.no_embed:
        embedder = None
    elif args.embed_url:
        embedder = RemoteEmbedder(args.embed_url)
    else:
        embedder = LocalEmbedder(args.model)
    try:
        server = make_server(embedder, args.host, args.port, home)
    except OSError as e:
        log.error("cannot bind %s:%d: %s", args.host, args.port, e)
        sys.exit(1)
    log.info("serving on %s (blast home: %s, projects: %s)", server.url, server.home,
             ", ".join(p.id for p in list_projects(server.home)) or "none yet")
    if args.host in ("0.0.0.0", "::", ""):
        ip = lan_address()
        log.warning("reachable from your local network%s; there is no auth, so anyone on it can "
                    "use the dashboard and write to the blackboard",
                    f" at http://{ip}:{server.server_address[1]}/" if ip else "")

    home = server.home
    prune_transcripts(home)  # expired copies go even when no isolated run comes along
    pinned = pinned_flags(args)
    server.pinned = pinned
    specs = agent_specs(args, cfg, home=home)
    try:
        buddy_gate = None if args.no_buddy else buddy_pipeline.gate_from_spec(args.buddy_gate)
    except ValueError as error:
        parser.error(f"--buddy-gate: {error}")
    watcher = audit_watcher = None
    if args.learn:  # a broken skill stops the server here, before the scheduler starts anything
        from .pipeline import SkillError
        from .pipeline.skill import load_skill
        try:
            load_skill("ltm", home=home)
        except SkillError as error:
            parser.error(f"--learn: {error}")
    board_audit = None
    if args.board_audit:  # likewise; nothing runs or is written before start()
        from .pipeline import BoardAudit, SkillError
        try:
            board_audit = BoardAudit(home)
        except SkillError as error:
            parser.error(f"--board-audit: {error}")
    if specs:
        from .harness.flowspec import load_flow_modules
        from .harness.scheduler import Scheduler

        load_flow_modules()   # $BLAST_FLOWS: the modules that register the flows fixed tasks run
        server.scheduler = Scheduler(home, spec_resolver=project_spec_resolver(args, home))
        for spec in specs:
            server.scheduler.subscribe(spec)
        seen = [config.file_mtime(home)]

        def reconfigure() -> None:
            """Rebuild the specs from flags + settings.json and hand them to the scheduler (runs in flight keep theirs)."""
            seen[0] = config.file_mtime(home)
            try:
                cfg = config.checked_config(home)
            except ValueError as error:
                log.error("keeping previous settings: %s", error)
                return
            server.scheduler.respec(agent_specs(args, cfg, home=home), max_attempts=config.attempts_default(cfg, pinned))
            log.info("settings: applied %s", config.config_path(home))

        def on_scan() -> None:
            liveness.beat(home)
            if config.file_mtime(home) != seen[0]:  # the operator edited the global file
                reconfigure()

        server.scheduler.max_attempts = config.attempts_default(cfg, pinned)
        server.scheduler.on_scan = on_scan
        liveness.write(home, agents=True, info={"pinned": pinned, "readonly": read_only_rows(args)})
        server.scheduler.start()
        if not args.no_buddy:  # spends on models, so only with agents on
            pipeline = buddy_pipeline.BuddyPipeline(server.buddy, buddy_gate)
            watcher = buddy_pipeline.BuddyPipelineWatcher(pipeline).start()
        log.info("agents: %s, watching every project's board", ", ".join(s.name for s in specs))

    if not args.no_next_guess:
        from .pipeline.engines import engine_from_spec
        server.next_engine = engine_from_spec(args.next_guess)

    if args.learn:
        from .pipeline import SkillError
        try:
            start_pipeline(server, gate=args.learn_gate, writer=args.learn_writer, dry_run=args.learn_dry_run)
        except SkillError as error:
            parser.error(f"--learn: {error}")
        if not args.learn_dry_run:  # a dry run writes no long-term memory, so nothing is promoted either
            from .memory.audit_watch import AuditWatcher
            embedder = _SharedEmbedder(server) if server.embedder is not None else None
            audit_watcher = AuditWatcher(home, embedder=embedder).start()

    if board_audit is not None:
        board_audit.start()

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        if audit_watcher is not None:
            audit_watcher.stop()
        if watcher is not None:
            watcher.stop()
        if board_audit is not None:
            board_audit.stop()
        if server.pipeline is not None:
            server.pipeline.stop()
        if server.scheduler is not None:
            try:
                grace = max(0.0, float(os.environ.get("BLAST_STOP_GRACE", "0")))
            except ValueError:
                grace = 0.0
            if grace != grace or grace == float("inf"):
                grace = 0.0
            # live runs get BLAST_STOP_GRACE seconds to finish; survivors are killed, recorded abandoned
            server.scheduler.stop(grace=grace)
        liveness.clear(server.home)
        server.server_close()
        log.info("stopped")


if __name__ == "__main__":
    main()
