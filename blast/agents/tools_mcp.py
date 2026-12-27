"""The stdio MCP tools of a run without a shell (``tool_surface="mcp"``), started by its runtime for
that run only. Only repository text and the operations the run's policy names cross this interface.
The server runs outside any sandbox of the model, so it checks every path and argument itself and
never uses a shell."""
from __future__ import annotations

import io
import json
import os
import re
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from itertools import islice
from pathlib import Path

LIMIT = 64 * 1024
MATCHES = 200           # search results of one call
FILES = 1000            # glob results of one call
MATCH_WIDTH = 500       # characters of one matching line
# Not walked by search and glob (``read`` still reaches them).
SKIP_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".worktrees"}
# No file-backed flags and no overrides of the run identity.
FLAGS = {"--form", "--summary", "--point", "--field", "--blocked", "--verified",
         "--scope", "--reason", "--cards", "--json"}
# For a run granted more than the gateway's verbs (``policy.GATEWAY_BOARD_OPS``); the CLI still
# checks which role may use each.
WIDE_FLAGS = {"--questions", "--todos", "--output-fields", "--items", "--flow", "--drop", "--retry",
              "--next", "--close", "--learning", "--pin", "--defer", "--answer", "--retest",
              "--unfreeze",
              "--verified", "-m", "--message", "--keep-worktree", "--ltm",
              "--form-json", "--decline", "--ref", "--full", "--all", "--preview", "--tag"}
ASK_FLAGS = {"--questions"}  # the only extra flag of ``ask`` on the gateway; its value comes from stdin
INLINE_ONLY = {"--items", "--flow"}  # any other value of these would name a file to read


def _tool(name: str, description: str, properties: dict, required: str) -> dict:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": [required], "additionalProperties": False}}


def tools(policy: dict) -> list:
    """The tools a run's policy (``board_ops``, ``memory_ops``, ``code_tool``, ``workspace_read``,
    ``read_tools``) offers."""
    from blast.policy import scoped_tools
    ops = policy["board_ops"]
    defs = {}
    strings = {"type": "array", "items": {"type": "string"}}
    skipped = ", ".join(sorted(SKIP_DIRS))
    defs["read"] = _tool("read", "Read numbered repository lines or list a directory. start is one-based.",
                         {"path": {"type": "string"}, "start": {"type": "integer", "minimum": 1},
                          "count": {"type": "integer", "minimum": 1}}, "path")
    defs["search"] = _tool("search", "Search repository files with a Python regular expression, line by line. "
                           f"glob limits the paths, e.g. src/**/*.py. Does not walk {skipped}.",
                           {"pattern": {"type": "string"}, "glob": {"type": "string"}}, "pattern")
    defs["glob"] = _tool("glob", "List repository files matching a path glob (*, ?, [..], **). "
                         f"Does not walk {skipped}.", {"pattern": {"type": "string"}}, "pattern")
    example = (' Example: {"args":["report","--form","-"],"stdin":"..."} with the full report form in stdin.'
               if "report" in ops else "")
    defs["board"] = _tool("board", f"Run blast bb {', '.join(ops)}.{example}",
                          {"args": strings, "stdin": {"type": "string"}}, "args")
    defs["mem"] = _tool("mem", "Run blast mem query on long-term memory. Memories are in English: query in English.", {"query": {"type": "string"}}, "query")
    defs["git"] = _tool("git", "Read-only git: log, show, blame, diff, grep. "
                        'Example: {"args":["log","--oneline","-n5"]}.', {"args": strings}, "args")
    return [defs[name] for name in scoped_tools(policy)]


def _inside(root: Path, path: str) -> Path:
    """``path`` with every link resolved; refused when it leaves the repository."""
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ValueError("outside repository")
    return target


def read(root: Path, path: str, start: int = 1, count: int = 300) -> str:
    target = _inside(root, path)
    if type(start) is not int or type(count) is not int or min(start, count) < 1:
        raise ValueError("start and count must be positive integers")
    end = start - 1 + min(count, 1000)
    if target.is_dir():
        return "\n".join(sorted(p.name for p in target.iterdir())[start - 1:end])
    if not target.is_file():
        raise ValueError("not a regular file")
    with target.open(errors="replace") as stream:
        lines = islice(stream, start - 1, end)
        text = io.StringIO()
        for n, line in enumerate(lines, start):
            text.write(f"{n}: {line}")
            if text.tell() > LIMIT:
                break
        return text.getvalue()


def _glob_regex(pattern: str) -> re.Pattern:
    """``*`` and ``?`` stay within one path part; ``**`` spans parts."""
    out = []
    for token in re.split(r"(\*\*/|\*\*|\*|\?|\[[^\]/]+\])", pattern):
        if token in ("**/", "**", "*", "?"):
            out.append({"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}[token])
        elif len(token) > 2 and token[0] == "[" and token[-1] == "]":
            body = token[1:-1].replace("\\", "\\\\")
            out.append("[" + ("^" + body[1:] if body[0] == "!" else body) + "]")
        else:
            out.append(re.escape(token))
    return re.compile("".join(out))


def _files(root: Path, pattern: str):
    """``(relative path, resolved file)`` of the regular files matching ``pattern``, in order. A
    link that leaves the repository is left out."""
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("glob must be text")
    wanted = _glob_regex(pattern)
    for directory, dirs, names in os.walk(root):  # does not follow linked directories
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(names):
            path = Path(directory) / name
            relative = path.relative_to(root).as_posix()
            if not wanted.fullmatch(relative):
                continue
            target = path.resolve()
            if target.is_relative_to(root) and target.is_file():
                yield relative, target


def glob(root: Path, pattern: str) -> str:
    found = [relative for relative, _ in islice(_files(root, pattern), FILES + 1)]
    if len(found) > FILES:
        found[FILES:] = ["[more files: narrow the pattern]"]
    return "\n".join(found)


def search(root: Path, pattern: str, glob: str = "**") -> str:
    if not isinstance(pattern, str) or not pattern:
        raise ValueError("pattern must be text")
    wanted = re.compile(pattern)
    out, size = [], 0
    for relative, target in _files(root, glob):
        try:
            with target.open(errors="replace") as stream:
                if "\0" in stream.read(4096):  # binary
                    continue
                stream.seek(0)
                for n, line in enumerate(stream, 1):
                    line = line.rstrip("\n")
                    if not wanted.search(line):
                        continue
                    out.append(f"{relative}:{n}: {line[:MATCH_WIDTH]}")
                    size += len(out[-1]) + 1
                    if len(out) >= MATCHES or size >= LIMIT - 1024:
                        return "\n".join([*out, "[more matches: narrow the pattern or glob]"])
        except OSError:
            continue
    return "\n".join(out)


def board(ops: list, args: list[str], stdin: str = "") -> str:
    if (not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args)
            or args[0] not in ops):
        raise ValueError("unsupported board operation")
    # Keep the CLI's normal run authorization. No model input is parsed as shell syntax.
    from blast.policy import GATEWAY_BOARD_OPS
    flags = FLAGS | (ASK_FLAGS if "ask" in ops else set())
    if not set(ops) <= set(GATEWAY_BOARD_OPS):
        flags |= WIDE_FLAGS
    for i, arg in enumerate(args):
        if arg.startswith("@") or (arg.startswith("-") and arg != "-" and arg not in flags):
            raise ValueError("unsupported board argument")
        if arg in INLINE_ONLY and args[0] != "ls":  # ``ls --items`` takes no value
            value = args[i + 1] if i + 1 < len(args) else ""
            if value != "-" and not value.lstrip().startswith(("[", "{")):
                raise ValueError(f"{arg} takes inline JSON or -")
    return _cli(["bb", *args], stdin)


def mem(query: str) -> str:
    if not isinstance(query, str) or not query:
        raise ValueError("query must be text")
    return _cli(["mem", "query", "--", query], "")


def git(root: Path, args: list[str]) -> str:
    """``blast code``: its allow list of subcommands and options, without a shell."""
    from blast.cli import code
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError("unsupported git arguments")
    argv = code.git_argv(args)
    if args[0] == "diff":  # git compares plain files, unasked, when a path is outside the repository
        for i, arg in enumerate(args[1:], 1):
            if not arg.startswith("-") or "--" in args[1:i]:
                _inside(root, arg)
    done = subprocess.run(argv, cwd=root, env=code.git_env(), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace", timeout=60)
    if done.returncode > 1:  # 1 is "differs" or "no match"
        raise ValueError(done.stderr)
    return done.stdout + done.stderr


def _cli(argv: list, stdin: str) -> str:
    if not os.environ.get("BLAST_RUN_ID"):
        raise ValueError("missing run identity")
    from blast.cli import main
    output = io.StringIO()
    original = sys.stdin
    try:
        sys.stdin = io.StringIO(stdin)
        with redirect_stdout(output), redirect_stderr(output):
            try:
                status = main(argv)
            except SystemExit as exc:
                status = exc.code
    finally:
        sys.stdin = original
    if status:
        raise ValueError(output.getvalue())
    return output.getvalue()


def dispatch(root: Path, policy: dict, method: str, params: dict) -> dict:
    if method == "initialize":
        return {"protocolVersion": params["protocolVersion"], "capabilities": {"tools": {}},
                "serverInfo": {"name": "blast", "version": "1"}}
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": tools(policy)}
    if method != "tools/call":
        raise KeyError(method)
    try:
        name, arguments = params["name"], params["arguments"]
        if name not in {t["name"] for t in tools(policy)}:
            raise ValueError("unknown tool")
        offered = {t["name"] for t in tools(policy)}
        if name == "read" and "glob" not in offered and _inside(root, arguments["path"]).is_dir():
            raise ValueError("listing a directory needs glob")
        if name == "board":
            result = board(policy["board_ops"], **arguments)
        elif name == "mem":
            result = mem(**arguments)
        else:  # the repository tools
            result = {"read": read, "search": search, "glob": glob, "git": git}[name](root, **arguments)
        error = False
    except Exception as exc:
        result, error = str(exc), True
    if len(result) > LIMIT:
        result = result[:LIMIT] + "\n[truncated]"
    return {"content": [{"type": "text", "text": result}], "isError": error}


def serve(root: Path, policy: dict) -> None:
    for line in sys.stdin:
        request = json.loads(line)
        if "id" not in request:
            continue
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        try:
            reply["result"] = dispatch(root, policy, request["method"], request.get("params", {}))
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Unsupported method"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    policy = json.loads(sys.argv[2])
    # -I ignores PYTHONPATH. SRT exposes the package through its own read-only
    # link and may deny the checkout parent. Ignore ambient overrides elsewhere.
    pylib = os.environ.get("BLAST_PYLIB") if policy.get("isolation") == "srt" else None
    sys.path.insert(0, pylib or str(Path(__file__).resolve().parents[2]))
    serve(Path(sys.argv[1]).resolve(), policy)
