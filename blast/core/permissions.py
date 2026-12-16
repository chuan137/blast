"""Run-scoped grants for one version of a file in another task of this project."""
from __future__ import annotations

import fcntl
import hashlib
import os
import stat
from contextlib import ExitStack
import re
import unicodedata

from .runs import pair_runs

REQUEST = "POLICY_REQUEST"
DECISION = "POLICY_DECISION"
USED = "POLICY_USED"


def _active(t, run_id):
    start = next((r["started"] for r in pair_runs(t["entries"])
                  if r["started"]["id"] == run_id and not r["finished"]), None)
    if not start or not start.get("item") or t["run"] == "closed":
        raise ValueError("permission request expired")
    policy = start.get("sandbox_policy") or {}
    # Records written before ``external_refs`` name the comment profile instead.
    if "ref" not in policy.get("board_ops", []) or not policy.get("external_refs",
                                                                  policy.get("profile") != "comment"):
        raise ValueError("this turn cannot request access")
    return start


def _decision(entries, request):
    return next((e["decision"] for e in entries if e["action"] == DECISION and e["request"] == request), None)


def decide(engine, task, request, decision):
    if decision not in ("once", "run", "deny"):
        raise ValueError("expected once, run or deny")
    with engine._open_board(task) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        state = engine._load_for_write(f, task)
        t = state["tasks"][task]
        event = next((e for e in t["entries"] if e["action"] == REQUEST and e["id"] == request), None)
        if not event or _decision(t["entries"], request):
            raise ValueError("unknown or already decided permission request")
        _active(t, event["started"])
        entry = engine._event(state, task, DECISION, started=event["started"], item=event["item"],
                              request=request, decision=decision, author="human")
        engine._commit(f, state, entry)
        return entry


def read_external_ref(engine, task, run_id, ref, reason, limit):
    """Check and consume under the run board lock. Return exactly the bytes checked."""
    match = re.fullmatch(r"refs/(t[1-9][0-9]*)/(.+)", ref) if isinstance(ref, str) else None
    if (not match or match[1] == task or len(ref) > 400
            or any(p in ("", ".", "..") for p in ref.split("/"))
            or any(unicodedata.category(c).startswith("C") for c in ref)):
        raise ValueError("expected a full refs/tN/file path in another task")
    if not isinstance(reason, str) or not 1 <= len(reason.strip()) <= 300:
        raise ValueError("supply --reason with 1 to 300 characters")
    # Resolve each component relative to an open directory, never through links.
    with ExitStack() as stack:
        try:
            parent = None
            parts = [engine.project.tasks_dir, match[1], "refs", *match[2].split("/")]
            for part in parts[:-1]:
                parent = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=parent)
            with os.fdopen(fd, "rb") as stream:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise ValueError("unavailable ref")
                raw = stream.read(limit + 1)
        except OSError:
            raise ValueError("unavailable ref") from None
    if len(raw) > limit:
        raise ValueError("ref too large")
    digest = hashlib.sha256(raw).hexdigest()
    with engine._open_board(task) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        state = engine._load_for_write(f, task)
        t = state["tasks"][task]
        start = _active(t, run_id)
        entries = t["entries"]
        requests = [e for e in entries if e["action"] == REQUEST and e["started"] == run_id]
        event = next((e for e in reversed(requests) if e["resource"] == ref and e["digest"] == digest), None)
        binding = dict(started=run_id, item=start["item"])
        if event:
            rid = event["id"]
            decision = _decision(entries, rid)
            if decision is None:
                raise ValueError("permission pending in Inbox; retry after approval")
            if decision == "deny":
                raise ValueError("permission denied for this run")
            used = any(e["action"] == USED and e["request"] == rid for e in entries)
            if decision == "run" or (decision == "once" and not used):
                entry = engine._event(state, task, USED, request=rid, **binding)
                engine._commit(f, state, entry)
                return dict(type="file", path=ref, project=engine.project_id, content=raw.decode(errors="replace"))
        if len(requests) >= 20:
            raise ValueError("run permission request limit reached")
        entry = engine._event(state, task, REQUEST, operation="read_ref", resource=ref, reason=reason.strip(),
                              digest=digest, role=start["role"], model=start.get("model"), **binding)
        engine._commit(f, state, entry)
    raise ValueError("permission requested in Inbox; retry after approval")
