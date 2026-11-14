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


def format_banner(ex, home: Path, log_enabled: bool,
                  stream: Optional[TextIO] = None, color: Optional[bool] = None,
                  capture: Optional[str] = None) -> str:
    """Format a startup summary with a multi-line ASCII art icon and side-by-side info."""
    home_path = str(home.expanduser())
    user_home = str(Path.home())
    if home_path.startswith(user_home + "/") or home_path == user_home:
        home_path = "~" + home_path[len(user_home):]

    target_stream = stream if stream is not None else sys.stderr
    use_color = (target_stream.isatty() and not os.environ.get("NO_COLOR")) if color is None else color
    encoding = getattr(target_stream, "encoding", None) or "utf-8"

    can_unicode = True
    try:
        "╭─╮│╰─╯○◈".encode(encoding)
    except (UnicodeEncodeError, LookupError):
        can_unicode = False

    if can_unicode:
        box_tl, box_tr, box_bl, box_br, box_h, box_v = "╭", "╮", "╰", "╯", "─", "│"
        node = "○"
        core = "◈"
        raw_icon = [
            "   ○       ○   ",
            "  ╭┴───────┴╮  ",
            "  │  ◈ ─ ◈  │  ",
            "  ╰┬───────┬╯  ",
        ]
    else:
        box_tl, box_tr, box_bl, box_br, box_h, box_v = "+", "+", "+", "+", "-", "|"
        node = "o"
        core = "*"
        raw_icon = [
            "   o       o   ",
            "  +---------+  ",
            "  |  * - *  |  ",
            "  +---------+  ",
        ]

    ESC = "\033["
    RESET = f"{ESC}0m" if use_color else ""
    BOLD = f"{ESC}1m" if use_color else ""
    DIM = f"{ESC}2m" if use_color else ""
    CYAN = f"{ESC}36m" if use_color else ""
    WHITE = f"{ESC}1;37m" if use_color else ""

    if use_color:
        col_icon = [
            f"   {CYAN}{node}{RESET}       {CYAN}{node}{RESET}   ",
            f"{DIM}{raw_icon[1]}{RESET}",
            f"{DIM}{raw_icon[2][:5]}{WHITE}{core}{DIM}{raw_icon[2][6:9]}{WHITE}{core}{DIM}{raw_icon[2][10:]}{RESET}",
            f"{DIM}{raw_icon[3]}{RESET}",
        ]
    else:
        col_icon = raw_icon

    cap = capture or "proxy"
    rows = [
        ("session", ex.session_id, ex.session_id),
        ("location", f"{home_path} / {ex.project or 'none (turns untagged)'}",
         f"{home_path} / {ex.project or 'none (turns untagged)'}"),
        ("capture", cap, cap),
        ("log", "enabled" if log_enabled else "disabled", "enabled" if log_enabled else "disabled"),
    ]

    label_width = max(8, max(len(k) for k, _, _ in rows))
    raw_info = [f"{k:<{label_width}} {v}" for k, v, _ in rows]
    if use_color:
        disp_info = [f"{DIM}{k:<{label_width}} {RESET}{disp_v}" for k, _, disp_v in rows]
    else:
        disp_info = raw_info

    icon_w = len(raw_icon[0])
    max_info = max(len(l) for l in raw_info)
    inner_w = icon_w + 3 + max_info

    rem = max(0, inner_w - 11)
    if use_color:
        top = f"{DIM}{box_tl}{box_h}{RESET} {BOLD}blast wrap{RESET} {DIM}{box_h * rem}{box_tr}{RESET}"
        bot = f"{DIM}{box_bl}" + box_h * (inner_w + 2) + f"{box_br}{RESET}"
    else:
        top = f"{box_tl}{box_h} blast wrap {box_h * rem}{box_tr}"
        bot = f"{box_bl}" + box_h * (inner_w + 2) + f"{box_br}"

    out = [top]
    for col_i, raw_inf, disp_inf in zip(col_icon, raw_info, disp_info):
        pad = " " * (max_info - len(raw_inf))
        out.append(f"{DIM}{box_v}{RESET} {col_i}   {disp_inf}{pad} {DIM}{box_v}{RESET}")
    out.append(bot)
    return "\n".join(out) + "\n"


def _banner(ex, home: Path, log_enabled: bool, capture: Optional[str] = None) -> None:
    """A boxed startup summary on stderr with a multi-line ASCII art icon on the left."""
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
        _logging(logging.CRITICAL, Path(os.devnull))
        args.event_log = None
    ex = _extractor(args, session_id, agent=Path(cmd[0]).name)
    env: Dict[str, str] = dict(os.environ)  # BLAST_HOME / BLAST_PROJECT pass through as set
    if args.bus:
        env["BLAST_BUS_URL"] = args.bus
    forward = forward_by_default(cmd, args, env)
    _banner(ex, _home(args), ex.log_path is not None,
            capture="https proxy" if forward else "base url")
    with tempfile.TemporaryDirectory(prefix="blast-wrap-") as tmp:
        rc = wrap(cmd, ex, upstream=args.upstream, port=args.port, env=env,
                  forward_dir=Path(tmp) / "certs" if forward else None)
    print(f"[blast] session {ex.session_id}: {ex.published} turn(s) published to bus channel {ex.channel}",
          file=sys.stderr)
    sys.exit(rc)


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    sp = sub.add_parser("wrap", parents=[common], help="run an agent with its traffic captured for LTM learning",
                        description="Run AGENT through a capture proxy on a free port (HTTPS_PROXY with a per-run CA "
                                    "for claude, OPENAI_BASE_URL for codex, ANTHROPIC_BASE_URL otherwise) "
                                    "and publish its turns to the bus for LTM extraction and learning; "
                                    "--bus is passed on as BLAST_BUS_URL.")
    extract_opts(sp, log_help="enable raw capture logging at this path", log_enable=True)
    sp.add_argument("--port", type=int, default=0, help="proxy port (default: any free port)")
    sp.add_argument("--upstream", help="model API base URL (default: the agent's base-URL env var, else by agent)")
    sp.add_argument("agent", nargs=argparse.REMAINDER, help="-- AGENT [ARGS...]")
    sp.set_defaults(fn=cmd_wrap, no_engine=True)
