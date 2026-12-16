"""The stdio MCP of a Codex run without a shell (the reviewer, a director, a comment turn). Only
repository text and the operations the run's policy names cross this interface."""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from contextlib import redirect_stderr, redirect_stdout
from itertools import islice
from pathlib import Path

LIMIT = 64 * 1024
# No file-backed flags and no overrides of the run identity.
FLAGS = {"--form", "--summary", "--point", "--field", "--blocked", "--verified",
         "--scope", "--reason", "--cards", "--json"}
# For a run granted more than a reviewer's verbs (``core.sandbox.TOOL_BOARD_OPS``); the CLI still
# checks which role may use each.
WIDE_FLAGS = {"--questions", "--todos", "--output-fields", "--items", "--flow", "--drop", "--retry",
              "--next", "--close", "--learning", "--pin", "--defer", "--answer", "--retest",
              "--form-json", "--decline", "--ref", "--full", "--all", "--preview", "--tag"}
REVIEWER_OPS = {"context", "refs", "ref", "diff", "report"}
INLINE_ONLY = {"--items", "--flow"}  # any other value of these would name a file to read


def _tool(name: str, description: str, properties: dict, required: str) -> dict:
    return {"name": name, "description": description,
            "inputSchema": {"type": "object", "properties": properties,
                            "required": [required], "additionalProperties": False}}


def tools(policy: dict) -> list:
    """The tools a run's policy (``board_ops``, ``memory_ops``, ``code_tool``, ``workspace_read``) offers."""
    ops = policy["board_ops"]
    out = []
    strings = {"type": "array", "items": {"type": "string"}}
    if policy["workspace_read"]:
        out.append(_tool("read", "Read numbered repository lines or list a directory. start is one-based.",
                         {"path": {"type": "string"}, "start": {"type": "integer", "minimum": 1},
                          "count": {"type": "integer", "minimum": 1}}, "path"))
    if ops:
        example = (' Example: {"args":["report","--form","-"],"stdin":"..."} with the full report form in stdin.'
                   if "report" in ops else "")
        out.append(_tool("board", f"Run blast bb {', '.join(ops)}.{example}",
                         {"args": strings, "stdin": {"type": "string"}}, "args"))
    if "query" in policy.get("memory_ops", ()):
        out.append(_tool("mem", "Run blast mem query on long-term memory.", {"query": {"type": "string"}}, "query"))
    if policy.get("code_tool"):
        out.append(_tool("code", 'Run blast code, read-only git. Example: {"args":["log","--oneline","-n5"]}.',
                         {"args": strings}, "args"))
    return out


def read(root: Path, path: str, start: int = 1, count: int = 300) -> str:
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ValueError("outside repository")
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


def board(ops: list, args: list[str], stdin: str = "") -> str:
    if (not isinstance(args, list) or not args or not all(isinstance(a, str) for a in args)
            or args[0] not in ops):
        raise ValueError("unsupported board operation")
    # Keep the CLI's normal run authorization. No model input is parsed as shell syntax.
    flags = FLAGS if set(ops) <= REVIEWER_OPS else FLAGS | WIDE_FLAGS
    for i, arg in enumerate(args):
        if arg.startswith("@") or (arg.startswith("-") and arg != "-" and arg not in flags):
            raise ValueError("unsupported board argument")
        if arg in INLINE_ONLY:
            value = args[i + 1] if i + 1 < len(args) else ""
            if value != "-" and not value.lstrip().startswith(("[", "{")):
                raise ValueError(f"{arg} takes inline JSON or -")
    return _cli(["bb", *args], stdin)


def mem(query: str) -> str:
    if not isinstance(query, str) or not query:
        raise ValueError("query must be text")
    return _cli(["mem", "query", "--", query], "")


def code(root: Path, args: list[str]) -> str:
    from blast.cli import code as git
    if not isinstance(args, list) or not all(isinstance(a, str) for a in args):
        raise ValueError("unsupported code arguments")
    done = subprocess.run(git.git_argv(args), cwd=root, env=git.git_env(), stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, errors="replace")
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
        if name == "read":
            result = read(root, **arguments)
        elif name == "board":
            result = board(policy["board_ops"], **arguments)
        elif name == "mem":
            result = mem(**arguments)
        else:
            result = code(root, **arguments)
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
    # -I avoids Python imports from a writable scratch directory.
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    serve(Path(sys.argv[1]).resolve(), json.loads(sys.argv[2]))
