"""blast wrap: run an agent through Blast's capture proxy for LTM extraction and learning.

    blast wrap [--bus URL] [--log | --log-file FILE] -- claude ...

The wrapper starts a capture proxy (for claude, its HTTPS_PROXY with a per-run CA, so the
base URL stays api.anthropic.com and Remote Control keeps working; with ANTHROPIC_BASE_URL set
it is the base URL that is pointed at the proxy, which chains through the original) and
publishes the agent's turns on the bus. It also sets BLAST_BUS_URL / BLAST_SESSION_ID in the
agent's process env; BLAST_HOME and BLAST_PROJECT are left as the caller set them.
"""
from __future__ import annotations

import argparse
import contextlib
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO

from .learn import _extractor, _home, _logging, extract_opts


def _wrap_session_dir(args, session_id: str) -> Path:
    filename = "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id).strip("_")
    filename = filename or "session"
    return _home(args) / "bus" / "sessions" / filename


def _wrap_log_path(args, session_id: str) -> Optional[Path]:
    custom_path = getattr(args, "log_file", None)
    if custom_path is not None:
        return Path(custom_path).expanduser()
    if not getattr(args, "log", False):
        return None
    return _wrap_session_dir(args, session_id) / "capture.jsonl"


def forward_by_default(cmd: List[str], args, env: Dict[str, str]) -> bool:
    """Capture claude as its HTTPS proxy unless that cannot work: a custom --upstream or an
    ANTHROPIC_BASE_URL already sends it elsewhere, or there is no openssl to make the CA.
    Keeping the real base URL is what leaves Claude's Remote Control available.

    With a base URL set the proxy takes its place instead, and wrap() chains through it."""
    return (Path(cmd[0]).name == "claude" and not getattr(args, "upstream", None)
            and not env.get("ANTHROPIC_BASE_URL") and shutil.which("openssl") is not None)


def project_at_home(project: Optional[str], home: Path) -> str:
    """``<project>@<home>``; the home is left out when it is the default ``~/.blast``."""
    name = project or "none"
    home = home.expanduser()
    if home.resolve() == (Path.home() / ".blast").resolve():
        return name
    home_path, user_home = str(home), str(Path.home())
    if home_path.startswith(user_home + "/"):
        home_path = "~" + home_path[len(user_home):]
    return f"{name}@{home_path}"


def format_banner(ex, home: Path, log_enabled: bool,
                  stream: Optional[TextIO] = None, color: Optional[bool] = None,
                  capture: Optional[str] = None) -> str:
    """A boxed startup summary: ``project <project>@<home>`` first, the session last."""
    target_stream = stream if stream is not None else sys.stderr
    use_color = (target_stream.isatty() and not os.environ.get("NO_COLOR")) if color is None else color
    encoding = getattr(target_stream, "encoding", None) or "utf-8"
    try:
        "╭─╮│╰╯".encode(encoding)
        tl, tr, bl, br, h, v = "╭", "╮", "╰", "╯", "─", "│"
    except (UnicodeEncodeError, LookupError):
        tl, tr, bl, br, h, v = "+", "+", "+", "+", "-", "|"

    ESC = "\033["
    RESET = f"{ESC}0m" if use_color else ""
    BOLD = f"{ESC}1m" if use_color else ""
    DIM = f"{ESC}2m" if use_color else ""

    rows = [
        ("project", project_at_home(ex.project, home)),
        ("capture", capture or "proxy"),
        ("log", "enabled" if log_enabled else "disabled"),
        ("session", ex.session_id),
    ]
    label_w = max(8, max(len(k) for k, _ in rows))
    info = [(f"{k:<{label_w}} {val}", f"{DIM}{k:<{label_w}}{RESET} {val}") for k, val in rows]

    inner_w = max(max(len(raw) for raw, _ in info), 12)
    rem = inner_w - 11  # "─ blast wrap " fills the rest of the top border
    top = f"{DIM}{tl}{h}{RESET} {BOLD}blast wrap{RESET} {DIM}{h * rem}{tr}{RESET}"
    out = [top]
    for raw, disp in info:
        out.append(f"{DIM}{v}{RESET} {disp}{' ' * (inner_w - len(raw))} {DIM}{v}{RESET}")
    out.append(f"{DIM}{bl}{h * (inner_w + 2)}{br}{RESET}")
    return "\n".join(out) + "\n"


def _banner(ex, home: Path, log_enabled: bool, capture: Optional[str] = None) -> None:
    """The boxed startup summary on stderr, only when stderr is a TTY: under blast's runner
    (captured()) stderr is a pipe and is recorded, so the box would pollute the run output."""
    if not sys.stderr.isatty():
        return
    print(format_banner(ex, home, log_enabled, capture=capture), file=sys.stderr)


def cmd_wrap(args) -> None:
    from ..extract import new_session_id, wrap
    cmd = args.agent[1:] if args.agent[:1] == ["--"] else args.agent
    if not cmd:
        raise SystemExit("blast wrap: give the agent command after --, e.g. blast wrap -- claude")
    session_id = args.session or new_session_id()
    args.log = _wrap_log_path(args, session_id)
    if args.log is not None:
        sdir = _wrap_session_dir(args, session_id)
        _logging(logging.WARNING, sdir / "proxy.log")
        args.event_log = sdir / "events.jsonl"
    else:
        # The terminal belongs to the agent: keep proxy diagnostics off stderr.
        _logging(logging.WARNING, _wrap_session_dir(args, session_id) / "proxy.log")
        args.event_log = None
    ex = _extractor(args, session_id, agent=Path(cmd[0]).name,
                    task=os.environ.get("BLAST_TASK"), item=os.environ.get("BLAST_ITEM"))
    env: Dict[str, str] = dict(os.environ)  # BLAST_HOME / BLAST_PROJECT pass through as set
    if args.bus:
        env["BLAST_BUS_URL"] = args.bus
    forward = forward_by_default(cmd, args, env)
    _banner(ex, _home(args), ex.log_path is not None,
            capture="https proxy" if forward else "base url")
    with tempfile.TemporaryDirectory(prefix="blast-wrap-") as tmp:
        rc = wrap(cmd, ex, upstream=args.upstream, port=args.port, env=env,
                  forward_dir=Path(tmp) / "certs" if forward else None)
    count = ex.published_textstream if ex.textstream else ex.published
    mode = "textstream" if ex.textstream else "turns"
    with contextlib.suppress(OSError):  # the terminal may be gone (SIGHUP)
        print(f"[blast] session {ex.session_id}: {count} turn(s) published to bus channel {ex.channel} "
              f"(extractor={mode})",
              file=sys.stderr)
    sys.exit(rc)


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    sp = sub.add_parser("wrap", parents=[common], help="run an agent with its traffic captured for LTM learning",
                        description="Run AGENT through a capture proxy on a free port (HTTPS_PROXY with a per-run CA "
                                    "for claude, OPENAI_BASE_URL for codex, ANTHROPIC_BASE_URL otherwise) "
                                    "and publish its turns to the bus for LTM extraction and learning; "
                                    "Claude Code uses textstream by default; --log retains the raw capture log. "
                                    "--bus is passed on as BLAST_BUS_URL.")
    extract_opts(sp, log_help="enable raw capture logging at this path", log_enable=True)
    sp.add_argument("--port", type=int, default=0, help="proxy port (default: any free port)")
    sp.add_argument("--upstream", help="model API base URL (default: the agent's base-URL env var, else by agent)")
    sp.add_argument("agent", nargs=argparse.REMAINDER, help="-- AGENT [ARGS...]")
    sp.set_defaults(fn=cmd_wrap, no_engine=True)
