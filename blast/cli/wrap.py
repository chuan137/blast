"""blast wrap: run an agent connected to blast, with nothing installed in its settings.

    blast wrap [--bus URL] [--log | --log-file FILE] [--no-blackboard] [--no-forward] -- claude ...

The wrapper starts a capture proxy (for claude, its HTTPS_PROXY with a per-run CA, so the
base URL stays api.anthropic.com and Remote Control keeps working; see --forward),
publishes the agent's turns on the bus, and, when blackboard injection is enabled for a resolved project, injects the blast-blackboard skill,
the session context in Claude's appended system prompt, and hooks and permissions (a per-run
plugin dir and --settings). It also sets BLAST_BUS_URL / BLAST_SESSION_ID in the agent's
process env; BLAST_HOME and BLAST_PROJECT are left as the caller set them.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import logging
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO

from .learn import _extractor, _logging, extract_opts
from .learn import _home
from .setup_claude import ALLOW, merge_settings
from .setup_common import SKILL_NAME, SKILL_SRC, blast_executable

SESSION_START_PROMPT = Path(__file__).resolve().parent.parent / "prompts" / "wrap" / "session_start.md"
TOPIC_PICKER = re.compile(r"\s*<topic_picker>.*?</topic_picker>", re.DOTALL)
# AskUserQuestion takes at most 4 options, and one of them is "None of these".
MAX_PICKER_TOPICS = 3
# The user's standing instructions for wrapped sessions, read from BLAST_HOME and the project dir.
INSTRUCTIONS_FILE = "instructions.md"


def _wrap_session_dir(args, session_id: str) -> Path:
    filename = "".join(c if c.isalnum() or c in "-_" else "_" for c in session_id).strip("_")
    filename = filename or "session"
    return _home(args) / "sessions" / filename


def _wrap_log_path(args, session_id: str) -> Optional[Path]:
    custom_path = getattr(args, "log_file", None)
    if custom_path is not None:
        return Path(custom_path).expanduser()
    if not getattr(args, "log", False):
        return None
    return _wrap_session_dir(args, session_id) / "capture.jsonl"


def inject_claude(cmd: List[str], plugin_dir: Path, system_prompt: Optional[str] = None) -> List[str]:
    """Add per-run Blast skill, system context, hooks and permissions to ``cmd``."""
    skill = plugin_dir / "skills" / SKILL_NAME / "SKILL.md"
    skill.parent.mkdir(parents=True)
    shutil.copyfile(SKILL_SRC, skill)
    manifest = plugin_dir / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"name": "blast", "description": "blast-blackboard skill"}), encoding="utf-8")
    settings = merge_settings({}, blast_executable())
    wrapped = [cmd[0], "--plugin-dir", str(plugin_dir), "--settings", json.dumps(settings), *cmd[1:]]
    if system_prompt:
        append_flag = "--append-system-prompt"
        existing = next((i for i, arg in enumerate(wrapped) if arg == append_flag), None)
        existing_equals = next((i for i, arg in enumerate(wrapped)
                                if arg.startswith(append_flag + "=")), None)
        if existing is not None and existing + 1 < len(wrapped):
            wrapped[existing + 1] += "\n\n" + system_prompt
        elif existing_equals is not None:
            wrapped[existing_equals] += "\n\n" + system_prompt
        else:
            wrapped.extend([append_flag, system_prompt])
    return wrapped


def _wrapped_system_prompt(args, ex) -> str:
    """The session prompt, plus the `blast bb ls` listing (capped at MAX_PICKER_TOPICS) and a
    topic-picker instruction when the session's project has open topics, then the user's
    instructions: BLAST_HOME/instructions.md for every project, the project dir's for this one."""
    from .. import BlastEngine
    from . import _hook_project_engine, cmd_ls

    template = SESSION_START_PROMPT.read_text(encoding="utf-8")
    engine = BlastEngine(str(_home(args)), project=ex.project or "")
    peng = _hook_project_engine(args, engine, {"cwd": ex.cwd})
    topics = ""
    if peng is not None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cmd_ls(argparse.Namespace(all=False, json=False), peng)
        topics = out.getvalue().strip()
    if not topics or topics.startswith("no open topics"):
        prompt = TOPIC_PICKER.sub("", template).strip()
    else:
        lines = topics.splitlines()
        if len(lines) > MAX_PICKER_TOPICS:
            hidden = len(lines) - MAX_PICKER_TOPICS
            lines = [*lines[:MAX_PICKER_TOPICS], f"... {hidden} more open topic(s); `blast bb ls` lists all"]
            topics = "\n".join(lines)
        prompt = template.format(project=peng.project_id, project_dir=peng.project_dir, topics=topics).strip()
    sources = [("global", _home(args) / INSTRUCTIONS_FILE)]
    if peng is not None:
        sources.append(("project", Path(peng.project_dir) / INSTRUCTIONS_FILE))
    for scope, path in sources:
        text = path.read_text(encoding="utf-8").strip() if path.is_file() else ""
        if text:
            prompt += f'\n\n<instructions scope="{scope}" source="{path}">\n{text}\n</instructions>'
    return prompt


def forward_by_default(cmd: List[str], args, env: Dict[str, str]) -> bool:
    """Capture claude as its HTTPS proxy unless that cannot work: a custom --upstream or an
    ANTHROPIC_BASE_URL already sends it elsewhere, or there is no openssl to make the CA.
    Keeping the real base URL is what leaves Claude's Remote Control available."""
    return (Path(cmd[0]).name == "claude" and not getattr(args, "upstream", None)
            and not env.get("ANTHROPIC_BASE_URL") and shutil.which("openssl") is not None)


def format_banner(ex, home: Path, asked: bool, injected: bool, log_enabled: bool,
                  stream: Optional[TextIO] = None, color: Optional[bool] = None,
                  capture: Optional[str] = None) -> str:
    """Format a startup summary with a multi-line ASCII art icon and side-by-side info."""
    home_path = str(home.expanduser())
    user_home = str(Path.home())
    if home_path.startswith(user_home + "/") or home_path == user_home:
        home_path = "~" + home_path[len(user_home):]

    if injected:
        board = "on  (skill + prompt + hooks + permissions)"
    elif not asked:
        board = "off (--no-blackboard)"
    elif not ex.project:
        board = "off (no project resolved)"
    else:
        board = "off (not claude)"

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
    AMBER = f"{ESC}33m" if use_color else ""
    CYAN = f"{ESC}36m" if use_color else ""
    WHITE = f"{ESC}1;37m" if use_color else ""
    GREEN = f"{ESC}32m" if use_color else ""

    if use_color:
        col_icon = [
            f"   {CYAN}{node}{RESET}       {CYAN}{node}{RESET}   ",
            f"{DIM}{raw_icon[1]}{RESET}",
            f"{DIM}{raw_icon[2][:5]}{WHITE}{core}{DIM}{raw_icon[2][6:9]}{WHITE}{core}{DIM}{raw_icon[2][10:]}{RESET}",
            f"{DIM}{raw_icon[3]}{RESET}",
        ]
    else:
        col_icon = raw_icon

    if use_color and board.startswith("on"):
        board_disp = f"{GREEN}on{RESET}" + board[2:]
    elif use_color and board.startswith("off"):
        board_disp = f"{AMBER}off{RESET}" + board[3:]
    else:
        board_disp = board

    rows = [
        ("session", ex.session_id, ex.session_id),
        ("location", f"{home_path} / {ex.project or 'none (turns untagged)'}",
         f"{home_path} / {ex.project or 'none (turns untagged)'}"),
        ("log", "enabled" if log_enabled else "disabled", "enabled" if log_enabled else "disabled"),
        ("board", board, board_disp),
    ]
    if capture:
        rows.insert(3, ("capture", capture, capture))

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


def _banner(ex, home: Path, asked: bool, injected: bool, log_enabled: bool,
            capture: Optional[str] = None) -> None:
    """A boxed startup summary on stderr with a multi-line ASCII art icon on the left."""
    print(format_banner(ex, home, asked, injected, log_enabled, capture=capture), file=sys.stderr)


def cmd_wrap(args) -> None:
    from ..extract import new_session_id, wrap
    cmd = args.agent[1:] if args.agent[:1] == ["--"] else args.agent
    if not cmd:
        raise SystemExit("blast wrap: give the agent command after --, e.g. blast wrap -- claude")
    session_id = args.session or new_session_id()
    _logging(logging.WARNING, _wrap_session_dir(args, session_id) / "proxy.log")  # the agent owns the terminal
    args.log = _wrap_log_path(args, session_id)
    args.event_log = _wrap_session_dir(args, session_id) / "events.jsonl"
    ex = _extractor(args, session_id, agent=Path(cmd[0]).name)
    blackboard = args.blackboard and bool(ex.project)
    env: Dict[str, str] = dict(os.environ)  # BLAST_HOME / BLAST_PROJECT pass through as set
    if args.bus:
        env["BLAST_BUS_URL"] = args.bus
    forward = forward_by_default(cmd, args, env) if args.forward is None else args.forward
    _banner(ex, _home(args), args.blackboard, blackboard, ex.log_path is not None,
            capture="https proxy" if forward else "base url")
    with tempfile.TemporaryDirectory(prefix="blast-wrap-") as tmp:
        if blackboard and Path(cmd[0]).name == "claude":
            cmd = inject_claude(cmd, Path(tmp) / "plugin", _wrapped_system_prompt(args, ex))
        rc = wrap(cmd, ex, upstream=args.upstream, port=args.port, env=env,
                  forward_dir=Path(tmp) / "certs" if forward else None)
    print(f"[blast] session {ex.session_id}: {ex.published} turn(s) published to bus channel {ex.channel}",
          file=sys.stderr)
    sys.exit(rc)


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    sp = sub.add_parser("wrap", parents=[common], help="run an agent with blast injected and its traffic captured",
                        description="Run AGENT through a capture proxy on a free port (HTTPS_PROXY with a per-run CA "
                                    "for claude, OPENAI_BASE_URL for codex, ANTHROPIC_BASE_URL otherwise) "
                                    "and connect it to blast: for claude the "
                                    "Blast system context, skill, hooks and permissions are injected for this run only; "
                                    "--bus is passed on as BLAST_BUS_URL. --no-blackboard only captures, as does a run with no resolvable project.")
    extract_opts(sp, log_help="enable raw capture logging at this path", log_enable=True)
    sp.add_argument("--port", type=int, default=0, help="proxy port (default: any free port)")
    sp.add_argument("--upstream", help="model API base URL (default: by agent)")
    sp.add_argument("--forward", action=argparse.BooleanOptionalAction, default=None,
                    help="capture as the agent's HTTPS_PROXY with a per-run CA instead of rewriting its "
                         "base URL, so the agent still talks to the real API and keeps Claude Remote Control "
                         "(default: on for claude unless --upstream or ANTHROPIC_BASE_URL is set or openssl "
                         "is missing; --no-forward rewrites the base URL)")
    sp.add_argument("--blackboard", action=argparse.BooleanOptionalAction, default=True,
                    help="inject Blast system context, skill, hooks and permissions (claude only; default on)")
    sp.add_argument("agent", nargs=argparse.REMAINDER, help="-- AGENT [ARGS...]")
    sp.set_defaults(fn=cmd_wrap, no_engine=True)
