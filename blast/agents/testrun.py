"""Run a project's test command once and keep a structured result (``blast bb test run``).

``run_tests(cmd, cwd)`` executes ``cmd`` in ``cwd`` and returns a JSON-able dict: exit code, duration,
passed/failed/skipped counts and failures ``[{file, line, name}]`` parsed from pytest output. When the
output is not pytest-shaped the counts stay None and the output tail is kept, so the exit code is
always the verdict. ``cache_key`` ties a result to the exact content (git tree) and command."""
from __future__ import annotations

import hashlib
import json
import re
import subprocess
import time
from typing import Any, Dict, List, Optional

TAIL_CHARS = 4000
DEFAULT_TIMEOUT = 1800.0

_COUNT = re.compile(r"(\d+) (passed|failed|skipped|error|errors|xfailed|xpassed|deselected)")
_SUMMARY = re.compile(r"^=+ .*\b(?:passed|failed|skipped|errors?)\b.* in [\d.]+s.*=+$|^\d+ (?:passed|failed|skipped|error).* in [\d.]+s")
_FAILED = re.compile(r"^FAILED (?P<file>[^\s:]+?)(?:::(?P<name>\S+))?(?: - .*)?$")
_LINE = re.compile(r"^(?P<file>[^\s:]+\.\w+):(?P<line>\d+): ")
_ERROR = re.compile(r"^ERROR (?P<file>[^\s:]+?)(?:::(?P<name>\S+))?(?: - .*)?$")


def cache_key(cwd: str, tree: str, cmd: str) -> str:
    """16 hex chars naming one (worktree, content, command) result."""
    return hashlib.sha256("\0".join((cwd, tree, cmd)).encode()).hexdigest()[:16]


def parse_pytest(output: str) -> Dict[str, Any]:
    """Counts and failures from pytest output; counts are None when no summary line is found."""
    counts: Dict[str, Optional[int]] = {"passed": None, "failed": None, "skipped": None}
    lines = output.splitlines()
    for line in reversed(lines):
        if _SUMMARY.search(line.strip()):
            found = {k: int(n) for n, k in _COUNT.findall(line)}
            counts = {"passed": found.get("passed", 0),
                      "failed": found.get("failed", 0) + found.get("error", 0) + found.get("errors", 0),
                      "skipped": found.get("skipped", 0)}
            break
    # ``file:line: Error`` lines (``--tb=line``) give the location of each failure.
    locs = [(m["file"], int(m["line"])) for m in map(_LINE.match, lines) if m]
    failures: List[Dict[str, Any]] = []
    for line in lines:
        m = _FAILED.match(line) or _ERROR.match(line)
        if m:
            f = m["file"]
            ln = next((n for p, n in locs if p == f or p.endswith("/" + f) or f.endswith("/" + p)), None)
            failures.append({"file": f, "line": ln, "name": m["name"]})
    return {**counts, "failures": failures}


def run_tests(cmd: str, cwd: str, *, timeout: float = DEFAULT_TIMEOUT) -> Dict[str, Any]:
    """Execute ``cmd`` (shell) in ``cwd`` and return the structured result (no tree/cmd bookkeeping)."""
    start = time.monotonic()
    timed_out = False
    try:
        p = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True, errors="replace",
                           timeout=timeout)
        code, out = p.returncode, (p.stdout or "") + (p.stderr or "")
    except subprocess.TimeoutExpired as e:
        timed_out, code = True, 124
        raw = [x for x in (e.stdout, e.stderr) if x]
        out = "".join(x.decode(errors="replace") if isinstance(x, bytes) else x for x in raw)
    res: Dict[str, Any] = {"exit_code": code, "duration_s": round(time.monotonic() - start, 2),
                           **parse_pytest(out), "timed_out": timed_out}
    res["output_tail"] = out[-TAIL_CHARS:]
    return res


def summary_line(res: Dict[str, Any]) -> str:
    if res.get("passed") is None:
        return f"exit {res.get('exit_code')} (counts not parsed)"
    return (f"{res['passed']} passed, {res['failed']} failed, {res['skipped']} skipped, "
            f"exit {res.get('exit_code')}")


def fill_provider(path, cwd: str) -> Optional[Dict[str, str]]:
    """The ``tests.json`` provider of a ``fill_from`` field: ``{"cmd", "line"}`` read from the tests ref at
    ``path``, only when it was run on the tree now in ``cwd`` (a moved-on tree fills nothing)."""
    from . import gitsnap
    res = json.loads(path.read_text(encoding="utf-8"))
    if not res.get("tree") or res["tree"] != gitsnap.tree(cwd):
        return None
    return {"cmd": str(res.get("cmd")), "line": summary_line(res)}
