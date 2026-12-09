"""Progress sidecar: while a Claude run is going, write a PROGRESS note to the board every ~10 minutes.

The sidecar reads the run's Claude transcript (``~/.claude/projects/<slug>/<sid>.jsonl``) incrementally and
condenses what is new into a short structured summary: the step so far, the current step, files touched and
tests run. It writes through ``BlastEngine.progress_run``, which refuses once the run has finished. It never
touches item state, attempts or turns, and any failure is only logged: the run is not affected.
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections import deque
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger("blast.progress")

PROGRESS_INTERVAL = 600.0  # seconds between notes; BLAST_PROGRESS_INTERVAL overrides
MAX_PROGRESS = 3  # notes per run
STOP_TIMEOUT = 5.0  # seconds stop() waits for the thread
_EDIT_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit"}
_TEST_RE = re.compile(r"\b(pytest|unittest|npm (run )?test|go test|cargo test|jest|vitest|make test)\b")
_FILES_SHOWN = 6


def interval_from_env(default: float = PROGRESS_INTERVAL) -> float:
    try:
        v = float(os.environ.get("BLAST_PROGRESS_INTERVAL", ""))
        return v if v > 0 else default
    except ValueError:
        return default


def transcript_path(cwd: Optional[str], sid: str, projects: Optional[Path] = None) -> Optional[Path]:
    """The transcript of session ``sid``: under the slug of ``cwd``, else any project directory."""
    root = projects or Path.home() / ".claude" / "projects"
    if cwd:
        p = root / re.sub(r"[^A-Za-z0-9]", "-", str(cwd)) / f"{sid}.jsonl"
        if p.is_file():
            return p
    try:
        return next(iter(root.glob(f"*/{sid}.jsonl")), None)
    except OSError:
        return None


def start_offset(cwd: Optional[str], sid: str, resume: bool, projects: Optional[Path] = None) -> int:
    """Where a run's own lines begin: the transcript's current size for a resumed session (call this
    before the process starts), 0 for a new one."""
    if not resume:
        return 0
    try:
        path = transcript_path(cwd, sid, projects)
        return path.stat().st_size if path else 0
    except OSError:
        return 0


class Digest:
    """What a transcript's new lines say: tool steps, files edited, tests run, the latest step."""

    def __init__(self) -> None:
        self.offset = 0
        self.steps = 0  # tool calls seen in all
        self.new = 0  # since the last note
        self.files: List[str] = []
        self.tests: Optional[str] = None
        self.recent: deque[str] = deque(maxlen=4)
        self.pending: Dict[str, str] = {}
        self.said: Optional[str] = None

    def _record(self, activity: str) -> None:
        activity = " ".join(activity.split())
        if len(activity) > 160:
            activity = activity[:159] + "…"
        if not self.recent or activity != self.recent[-1]:
            self.recent.append(activity)

    def feed(self, path: Path) -> None:
        with open(path, "rb") as f:
            f.seek(self.offset)
            data = f.read()
        end = data.rfind(b"\n") + 1  # only whole lines; a half-written one waits
        self.offset += end
        for line in data[:end].decode("utf-8", "replace").splitlines():
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            msg = rec.get("message") if isinstance(rec, dict) else None
            if not isinstance(msg, dict) or not isinstance(msg.get("content"), list):
                continue
            for blk in msg["content"]:
                if not isinstance(blk, dict):
                    continue
                kind = blk.get("type")
                if rec.get("type") == "user" and kind == "tool_result":
                    action = self.pending.pop(blk.get("tool_use_id"), None)
                    if action:
                        status = "工具报错" if blk.get("is_error") else "工具已返回"
                        self._record(f"{status} · {action}")
                elif rec.get("type") == "assistant":
                    if kind == "text" and str(blk.get("text") or "").strip():
                        self.said = " ".join(str(blk["text"]).split())
                    elif kind == "tool_use" and isinstance(blk.get("input"), dict):
                        self._tool(str(blk.get("name") or ""), blk["input"])
                        if blk.get("id"):
                            self.pending[blk["id"]] = self.recent[-1]

    def _tool(self, name: str, inp: Dict[str, Any]) -> None:
        self.steps += 1
        self.new += 1
        path = inp.get("file_path") or inp.get("path") or inp.get("notebook_path")
        if name in _EDIT_TOOLS and isinstance(path, str):
            if path not in self.files:
                self.files.append(path)
        if name == "Bash":
            cmd = " ".join(str(inp.get("command") or "").split())
            if _TEST_RE.search(cmd):
                self.tests = cmd
            detail = inp.get("description") or cmd
        elif name in {"Grep", "Glob"}:
            detail = " ".join(str(v) for v in (inp.get("pattern"), path) if v)
        else:
            detail = inp.get("description") or path or ""
        self._record(f"{name} {detail}")

    def summary(self, n: int, minutes: float) -> Dict[str, Any]:
        def cut(s: str, k: int = 280) -> str:
            return s if len(s) <= k else s[:k - 1] + "…"
        shown = [os.path.basename(p) for p in self.files[:_FILES_SHOWN]]
        more = len(self.files) - len(shown)
        latest = self.recent[-1] if self.recent else self.said or ""
        headline = latest
        if self.said and self.recent:
            headline = f"{cut(self.said, 55)} · {latest}"
        points = []
        if self.said:
            points.append(f"Agent 说明：{cut(self.said, 200)}")
        if self.recent:
            points.append(f"当前步骤（最近记录）：{latest}")
        if len(self.recent) > 1:
            points.append("本次近期活动：" + " → ".join(cut(action, 65) for action in self.recent))
        points.append(f"工具调用：本次 {self.new}，累计 {self.steps}")
        if shown:
            points.append("调用编辑工具的文件：" + ", ".join(shown) + (f" 等 {len(self.files)} 个" if more else ""))
        if self.tests:
            points.append(f"最近测试命令：{cut(self.tests, 200)}")
        return {"title": cut(f"运行中检查点 {n}（约 {round(minutes)} 分钟）· {headline}", 160),
                "points": [cut(point, 300) for point in points]}



class Sidecar:
    """A thread writing at most ``limit`` PROGRESS notes of one run, one per ``interval`` seconds that had news."""

    def __init__(self, eng: Any, task: str, started: str, *, author: str, item: Optional[str], cwd: Optional[str],
                 sid: str, interval: float = PROGRESS_INTERVAL, limit: int = MAX_PROGRESS,
                 projects: Optional[Path] = None, offset: int = 0) -> None:
        self.eng, self.task, self.started, self.author, self.item = eng, task, started, author, item
        self.cwd, self.sid, self.interval, self.limit, self.projects = cwd, sid, interval, limit, projects
        self.written = 0
        self._stop = threading.Event()
        self._digest = Digest()
        self._digest.offset = offset  # fixed by the runner before the process starts
        self._thread = threading.Thread(target=self._loop, name=f"progress-{started}", daemon=True)

    def start(self) -> "Sidecar":
        self._thread.start()
        return self

    def stop(self, timeout: float = STOP_TIMEOUT) -> None:
        """Stop and join for at most ``timeout`` s; a stuck thread is only logged. A note written late is
        refused by ``progress_run`` once the run has finished."""
        self._stop.set()
        self._thread.join(timeout)
        if self._thread.is_alive():
            log.warning("progress sidecar of %s did not stop within %ss", self.started, timeout)

    def _loop(self) -> None:
        elapsed = 0.0
        while not self._stop.wait(self.interval):
            elapsed += self.interval
            try:
                if self.tick(elapsed / 60) and self.written >= self.limit:
                    return
            except Exception:
                log.exception("progress sidecar of %s failed", self.started)

    def tick(self, minutes: float) -> bool:
        """Write one note if the transcript has news; True if one was written."""
        if self.written >= self.limit or self._stop.is_set():
            return False
        path = transcript_path(self.cwd, self.sid, self.projects)
        if path is None:
            return False
        self._digest.feed(path)
        if not self._digest.recent and not self._digest.said:
            return False
        eid = self.eng.progress_run(self.task, self.started, self._digest.summary(self.written + 1, minutes),
                                    author=self.author, item=self.item)
        if eid is None:
            return False
        self.written += 1
        self._digest.recent.clear()
        self._digest.said = None
        self._digest.new = 0
        return True
