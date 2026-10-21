"""blast wrap: run an agent connected to blast, with nothing installed in its settings.

    blast wrap [--bus URL] [--log FILE] [--no-blackboard] -- claude ...

The wrapper starts a capture proxy, publishes the agent's turns on the bus, and gives the
agent what `blast setup claude` would otherwise write to disk: the blast-blackboard skill,
the hooks and the permissions (a per-run plugin dir and --settings, Claude Code only), and
BLAST_BUS_URL / BLAST_SESSION_ID in the agent's process env. BLAST_HOME and BLAST_PROJECT
are left as the caller set them.
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from .learn import _extractor, _logging, extract_opts
from .setup_claude import ALLOW, merge_settings
from .setup_common import SKILL_NAME, SKILL_SRC, blast_executable


def inject_claude(cmd: List[str], plugin_dir: Path) -> List[str]:
    """``cmd`` plus the skill (as a per-run plugin) and the blast hooks/permissions."""
    skill = plugin_dir / "skills" / SKILL_NAME / "SKILL.md"
    skill.parent.mkdir(parents=True)
    shutil.copyfile(SKILL_SRC, skill)
    manifest = plugin_dir / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"name": "blast", "description": "blast blackboard skill"}), encoding="utf-8")
    settings = merge_settings({}, blast_executable())
    return [cmd[0], "--plugin-dir", str(plugin_dir), "--settings", json.dumps(settings), *cmd[1:]]


def _banner(ex, cmd: List[str], asked: bool, injected: bool) -> None:
    """A boxed startup summary on stderr: where events go, which project, what was injected."""
    bus = ex.bus
    where = str(bus.path(ex.channel)) if hasattr(bus, "path") else f"{bus.url} channel {ex.channel}"
    if injected and Path(cmd[0]).name == "claude":
        board = "on  (skill + hooks + permissions)"
    elif not asked:
        board = "off (--no-blackboard)"
    elif not ex.project:
        board = "off (no project resolved)"
    else:
        board = "off (not claude)"
    rows = [("agent", " ".join(cmd[:1])), ("session", ex.session_id), ("project", ex.project or "none (turns untagged)"),
            ("bus", where), ("board", board)]
    lines = [f"{k:<8}{v}" for k, v in rows]
    width = max(len(l) for l in lines + ["blast wrap"]) + 2
    out = ["\u2554" + "\u2550" * width + "\u2557", "\u2551 " + "\u2736 blast wrap".ljust(width - 1) + "\u2551",
           "\u255f" + "\u2500" * width + "\u2562"]
    out += ["\u2551 " + l.ljust(width - 1) + "\u2551" for l in lines]
    out.append("\u255a" + "\u2550" * width + "\u255d")
    print("\n".join(out), file=sys.stderr)


def cmd_wrap(args) -> None:
    from ..extract import new_session_id, wrap
    cmd = args.agent[1:] if args.agent[:1] == ["--"] else args.agent
    if not cmd:
        raise SystemExit("blast wrap: give the agent command after --, e.g. blast wrap -- claude")
    _logging(logging.WARNING)  # the agent owns the terminal
    ex = _extractor(args, args.session or new_session_id(), agent=Path(cmd[0]).name)
    blackboard = args.blackboard and bool(ex.project)
    _banner(ex, cmd, args.blackboard, blackboard)

    env: Dict[str, str] = dict(os.environ)  # BLAST_HOME / BLAST_PROJECT pass through as set
    if args.bus:
        env["BLAST_BUS_URL"] = args.bus
    with tempfile.TemporaryDirectory(prefix="blast-wrap-") as tmp:
        if blackboard and Path(cmd[0]).name == "claude":
            cmd = inject_claude(cmd, Path(tmp) / "plugin")
        rc = wrap(cmd, ex, upstream=args.upstream, port=args.port, env=env)
    print(f"[blast] session {ex.session_id}: {ex.published} turn(s) published to bus channel {ex.channel}",
          file=sys.stderr)
    sys.exit(rc)


def add_parsers(sub: Any, common: argparse.ArgumentParser) -> None:
    sp = sub.add_parser("wrap", parents=[common], help="run an agent with blast injected and its traffic captured",
                        description="Run AGENT through a capture proxy on a free port (ANTHROPIC_BASE_URL, or "
                                    "OPENAI_BASE_URL for codex) and connect it to blast: for claude the "
                                    "blast-blackboard skill, hooks and permissions are injected for this run only; "
                                    "--bus is passed on as BLAST_BUS_URL. --no-blackboard only captures, as does a run with no resolvable project.")
    extract_opts(sp)
    sp.add_argument("--port", type=int, default=0, help="proxy port (default: any free port)")
    sp.add_argument("--upstream", help="model API base URL (default: by agent)")
    sp.add_argument("--blackboard", action=argparse.BooleanOptionalAction, default=True,
                    help="inject the blast-blackboard skill, hooks and permissions (claude only; default on)")
    sp.add_argument("agent", nargs=argparse.REMAINDER, help="-- AGENT [ARGS...]")
    sp.set_defaults(fn=cmd_wrap, no_engine=True)
