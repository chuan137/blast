"""Script hooks: ``scripts/<name>`` of a skill directory, one JSON object in and one out.

The script is started from an argument list (no shell), in an empty temporary directory, with an
environment holding only PATH and the locale: no credential of the caller reaches it. It leads its
own process group, which is killed at the timeout, past the output limit and after it exits.
"""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Mapping

TIMEOUT = 60.0
MAX_OUTPUT = 1 << 20  # bytes of stdout
_STDERR_TAIL = 500


class HookError(RuntimeError):
    """The script failed, took too long, said too much or answered with something else than an object."""


def script_env() -> Dict[str, str]:
    return {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "LANGUAGE") or k.startswith("LC_")}


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def _read(proc: subprocess.Popen, deadline: float, max_output: int) -> "tuple[bytes, bytes]":
    """(stdout, the end of stderr) until both close."""
    out, err = bytearray(), bytearray()
    with selectors.DefaultSelector() as sel:
        sel.register(proc.stdout, selectors.EVENT_READ, out)
        sel.register(proc.stderr, selectors.EVENT_READ, err)
        while sel.get_map():
            left = deadline - time.monotonic()
            if left <= 0:
                raise HookError("timed out")
            for key, _ in sel.select(left):
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    sel.unregister(key.fileobj)
                    continue
                key.data.extend(chunk)
                if key.data is err:
                    del err[:-_STDERR_TAIL]
                elif len(out) > max_output:
                    raise HookError(f"more than {max_output} bytes of output")
    return bytes(out), bytes(err)


def run_script(script: Path, root: Path, data: Mapping[str, Any], *, timeout: float = TIMEOUT,
               max_output: int = MAX_OUTPUT) -> Dict[str, Any]:
    """The object ``script`` answers to ``data``; HookError otherwise. ``root`` is the skill directory,
    which the script must still lie inside (checked again: a link may have changed since loading)."""
    path = Path(script).resolve()
    if Path(root).resolve() not in path.parents:
        raise HookError(f"{script.name}: leaves the skill directory")
    deadline = time.monotonic() + timeout
    with tempfile.TemporaryDirectory(prefix="blast-hook-") as cwd, tempfile.TemporaryFile() as stdin:
        stdin.write(json.dumps(data, ensure_ascii=False, default=str).encode("utf-8"))
        stdin.seek(0)
        try:
            proc = subprocess.Popen([str(path)], cwd=cwd, env=script_env(), stdin=stdin, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            raise HookError(f"{script.name}: cannot start: {e}") from e
        try:
            out, err = _read(proc, deadline, max_output)
            proc.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise HookError(f"{script.name}: timed out after {timeout:g}s") from None
        except HookError as e:
            raise HookError(f"{script.name}: {e}") from None
        finally:
            _kill_group(proc)
            proc.wait()
            proc.stdout.close()
            proc.stderr.close()
    if proc.returncode != 0:
        raise HookError(f"{script.name}: exit {proc.returncode}: {err.decode('utf-8', 'replace').strip()}")
    try:
        answer = json.loads(out)
    except (ValueError, RecursionError):
        raise HookError(f"{script.name}: the output is not JSON") from None
    if not isinstance(answer, dict):
        raise HookError(f"{script.name}: the output is not a JSON object")
    return answer


__all__ = ["HookError", "MAX_OUTPUT", "TIMEOUT", "run_script", "script_env"]
