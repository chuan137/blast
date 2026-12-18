"""P2c red: the runtime adapters only map a ``PermissionSnapshot`` to launch arguments; ``effective()``
no longer branches on the runtime and ``_with_claude_overrides`` is gone.

Contract the implementer builds to (the names are fixed here; the locations are ``blast.agents.runtimes``):

- ``claude_launch(snapshot) -> (tools, allowed, mcp_grant, prompt_note)``. ``tools`` and ``allowed`` are lists of
  Claude rule strings (the lists that become ``--tools`` and ``--allowed-tools``). ``mcp_grant`` is
  ``scoped_grant(snapshot)`` when ``tool_surface == "mcp"``, else None. ``prompt_note`` is the note appended to the
  system prompt: ``""`` when ``tool_surface == "runtime"``, else a non-empty string.
- ``codex_launch(snapshot) -> config``, a dict with keys ``sandbox`` (``read-only`` | ``workspace-write``),
  ``shell_tool`` (bool), ``writable_roots`` (list of the snapshot's ``blast_home.write`` names, relative to the
  home; ``[]`` for a run without a shell), and ``mcp_grant`` (``scoped_grant`` as above, or None).

D1 pure function, D2 baseline argv/config through resolve + adapter, D3 custom role's tools/allowed translated at
load, D4 deletion. D5 (no regression) is the existing files, unchanged.

Red today: neither adapter function exists (D1, D2); the custom-role snapshot has no Claude lists and no
translated shell or read fields (D3); ``effective`` still branches on the runtime and ``runner`` still calls it (D4).
"""
from __future__ import annotations

import ast
import inspect
import textwrap
from pathlib import Path

import pytest

import blast
from blast.core.fleet import builtin_coding_fleet, clear_cache, load_fleet
from blast.policy import resolve, role_profile_name

pytestmark = pytest.mark.unit

FLEET = builtin_coding_fleet().roles
PROFILE_OF = {"explorer": "explorer", "reviewer": "reviewer", "implementer": "implementer",
              "tester": "tester", "planner": "director"}
ROLES = ("explorer", "reviewer", "implementer", "tester", "planner")
MODES = ("normal", "comment")

BLAST_DIR = Path(blast.__file__).resolve().parent
RUNTIMES_PY = BLAST_DIR / "agents" / "runtimes.py"
SANDBOX_PY = BLAST_DIR / "core" / "sandbox.py"
RUNNER_PY = BLAST_DIR / "agents" / "runner.py"


def _adapter(name):
    from blast.agents import runtimes
    fn = getattr(runtimes, name, None)
    assert fn is not None, f"blast.agents.runtimes.{name} is missing (P2c): the runtime adapter maps a snapshot"
    return fn


def _snapshot(role, mode):
    return resolve(FLEET[role], PROFILE_OF[role], mode, "none")


def _rules(value):
    """A Claude rule list as a tuple, whether the adapter returns a list or the comma-joined string."""
    if isinstance(value, str):
        return tuple(r for r in value.split(",") if r)
    return tuple(value or ())


def _grant(board, memory, code):
    return {"board_ops": tuple(board), "memory_ops": tuple(memory), "code_tool": code}


def _normal_grant(grant):
    """A scoped grant reduced to the three fields the tests compare, as tuples."""
    if grant is None:
        return None
    return {"board_ops": tuple(grant["board_ops"]), "memory_ops": tuple(grant["memory_ops"]),
            "code_tool": bool(grant["code_tool"])}


SHOW_READ = ("show", "context", "ref", "refs", "diff", "ls")
SCOPED4 = ("mcp__blast__read", "mcp__blast__search", "mcp__blast__glob", "mcp__blast__board")
SCOPED5 = (*SCOPED4, "mcp__blast__mem")
SHELL_TOOLS = ("Bash", "Read", "Grep", "Glob")
WRITE_TOOLS = (*SHELL_TOOLS, "Edit", "Write")

# The launch values as the launchers build them today (the P2 baseline), written out by hand. The Codex
# planner drops commit and merge: a Codex run without a shell has no git verbs (its scoped tools stand in).
CLAUDE_BASELINE = {
    ("explorer", "normal"): (SHELL_TOOLS, SHELL_TOOLS, None),
    ("explorer", "comment"): ((), SCOPED5, _grant(SHOW_READ, ("query",), False)),
    ("reviewer", "normal"): ((), SCOPED4, _grant(("context", "refs", "ref", "diff", "report"), (), False)),
    ("reviewer", "comment"): ((), SCOPED4, _grant(("context", "refs", "ref", "diff"), (), False)),
    ("implementer", "normal"): (WRITE_TOOLS, WRITE_TOOLS, None),
    ("implementer", "comment"): ((), SCOPED5, _grant(SHOW_READ, ("query",), False)),
    ("tester", "normal"): (WRITE_TOOLS, WRITE_TOOLS, None),
    ("tester", "comment"): ((), SCOPED5, _grant(SHOW_READ, ("query",), False)),
    ("planner", "normal"): ((), (*SCOPED5, "mcp__blast__git"),
                            _grant(("report", "ask", "yield", *SHOW_READ, "commit", "merge"), ("query",), True)),
    ("planner", "comment"): ((), SCOPED5, _grant(SHOW_READ, ("query",), False)),
}
CODEX_BASELINE = {
    ("explorer", "normal"): ("workspace-write", True, (".",), None),
    ("explorer", "comment"): ("read-only", False, (), _grant(SHOW_READ, ("query",), False)),
    ("reviewer", "normal"): ("read-only", False, (), _grant(("context", "refs", "ref", "diff", "report"), (), False)),
    ("reviewer", "comment"): ("read-only", False, (), _grant(("context", "refs", "ref", "diff"), (), False)),
    ("implementer", "normal"): ("workspace-write", True, (".",), None),
    ("implementer", "comment"): ("read-only", False, (), _grant(SHOW_READ, ("query",), False)),
    ("tester", "normal"): ("workspace-write", True, (".",), None),
    ("tester", "comment"): ("read-only", False, (), _grant(SHOW_READ, ("query",), False)),
    ("planner", "normal"): ("read-only", False, (),
                            _grant(("report", "ask", "yield", *SHOW_READ), ("query",), True)),
    ("planner", "comment"): ("read-only", False, (), _grant(SHOW_READ, ("query",), False)),
}


# -- D1: the mapping is a pure function of the snapshot -------------------------------------------

@pytest.mark.parametrize("name", ["claude_launch", "codex_launch"])
def test_adapter_takes_one_snapshot_and_no_role_definition(name):
    params = list(inspect.signature(_adapter(name)).parameters.values())
    assert len(params) == 1, f"{name} must take the snapshot alone, got {[p.name for p in params]}"
    annotation = params[0].annotation
    assert "RoleDef" not in str(annotation), f"{name} must not take a RoleDef"


@pytest.mark.parametrize("name", ["claude_launch", "codex_launch"])
def test_adapter_refuses_a_role_definition(name):
    with pytest.raises((TypeError, AttributeError, ValueError)):
        _adapter(name)(FLEET["explorer"])


@pytest.mark.parametrize("role, mode", [(r, m) for r in ROLES for m in MODES])
def test_claude_launch_is_repeatable_and_order_independent(role, mode):
    claude_launch = _adapter("claude_launch")
    snap = _snapshot(role, mode)
    first = claude_launch(snap)
    claude_launch(_snapshot("planner" if role != "planner" else "explorer", "normal"))  # another run in between
    assert claude_launch(snap) == first
    assert claude_launch(_snapshot(role, mode)) == first


@pytest.mark.parametrize("role, mode", [(r, m) for r in ROLES for m in MODES])
def test_codex_launch_is_repeatable_and_order_independent(role, mode):
    codex_launch = _adapter("codex_launch")
    snap = _snapshot(role, mode)
    first = codex_launch(snap)
    codex_launch(_snapshot("planner" if role != "planner" else "explorer", "normal"))
    assert codex_launch(snap) == first
    assert codex_launch(_snapshot(role, mode)) == first


# -- D2: resolve + adapter gives the p2a/p2b baseline argv and config -----------------------------

@pytest.mark.parametrize("role, mode", [(r, m) for r in ROLES for m in MODES])
def test_claude_launch_of_resolve_matches_the_baseline(role, mode):
    tools, allowed, grant, note = _adapter("claude_launch")(_snapshot(role, mode))
    want_tools, want_allowed, want_grant = CLAUDE_BASELINE[(role, mode)]
    assert _rules(tools) == want_tools, f"{role}/{mode}: --tools"
    assert _rules(allowed) == want_allowed, f"{role}/{mode}: --allowed-tools"
    assert _normal_grant(grant) == (
        None if want_grant is None else {k: (tuple(v) if isinstance(v, (list, tuple)) else v)
                                         for k, v in want_grant.items()}), f"{role}/{mode}: scoped grant"
    assert isinstance(note, str)
    assert (note == "") == (_snapshot(role, mode).tool_surface == "runtime"), f"{role}/{mode}: prompt note"


@pytest.mark.parametrize("role, mode", [(r, m) for r in ROLES for m in MODES])
def test_codex_launch_of_resolve_matches_the_baseline(role, mode):
    config = _adapter("codex_launch")(_snapshot(role, mode))
    sandbox, shell_tool, roots, grant = CODEX_BASELINE[(role, mode)]
    assert config["sandbox"] == sandbox, f"{role}/{mode}: sandbox mode"
    assert config["shell_tool"] is shell_tool, f"{role}/{mode}: shell tool"
    assert tuple(config["writable_roots"]) == roots, f"{role}/{mode}: writable roots"
    got = _normal_grant(config["mcp_grant"])
    want = None if grant is None else {k: (tuple(v) if isinstance(v, (list, tuple)) else v)
                                       for k, v in grant.items()}
    assert got == want, f"{role}/{mode}: scoped grant"


# -- D3: tools/allowed are translated at load, and the result is the old path's snapshot ----------

def _custom_explorer(tmp_path, body):
    fdir = tmp_path / "fleets" / "mine"
    (fdir / "roles" / "explorer").mkdir(parents=True, exist_ok=True)
    (fdir / "fleet.yaml").write_text("name: mine\nversion: 1\nextends: coding\n")
    (fdir / "roles" / "explorer" / "role.yaml").write_text(
        textwrap.dedent(f"schema: role.blast/v1\nname: explorer\n{body}"))
    clear_cache()
    return load_fleet("mine", tmp_path).roles["explorer"]


# The explicit expected snapshot fields, equal to what effective(role, runtime="claude") gives today.
D3_CASES = [
    pytest.param("tools: [Bash, Read, Grep]\n", {
        "shell": True, "workspace": False, "read_tools": ("read", "search"), "code_tool": False,
        "board_ops": ("report", "ask", "yield", "show", "context", "ref", "refs", "diff", "ls"),
        "memory_ops": ("query",), "tool_surface": "runtime",
        "claude_tools": ("Bash", "Read", "Grep"), "claude_allowed": ("Bash", "Read", "Grep", "Glob")},
        id="tools-with-bash"),
    pytest.param("allowed: [Bash, Read, Grep]\n", {
        "shell": True, "workspace": False, "read_tools": ("read", "search", "glob"), "code_tool": False,
        "board_ops": ("report", "ask", "yield", "show", "context", "ref", "refs", "diff", "ls"),
        "memory_ops": ("query",), "tool_surface": "runtime",
        "claude_tools": ("Bash", "Read", "Grep", "Glob"), "claude_allowed": ("Bash", "Read", "Grep")},
        id="allowed-with-bash"),
    pytest.param("tools: [Read, Grep, Glob]\nallowed: [mcp__blast__read]\n", {
        "shell": False, "workspace": False, "read_tools": ("read", "search", "glob"), "code_tool": False,
        "board_ops": (), "memory_ops": (), "tool_surface": "mcp",
        "claude_tools": (), "claude_allowed": ("mcp__blast__read", "mcp__blast__search", "mcp__blast__glob")},
        id="no-shell"),
]


@pytest.mark.parametrize("body, want", D3_CASES)
def test_custom_tools_and_allowed_are_translated_at_load(tmp_path, body, want):
    role = _custom_explorer(tmp_path, body)
    assert role.profile_spec is not None, "the loaded role has no profile (P2c: tools/allowed decide it at load)"
    assert role.profile_spec.shell is want["shell"], "profile shell is not decided at load"
    assert (role.profile_spec.workspace == "rw") is want["workspace"], "profile workspace is not decided at load"


@pytest.mark.parametrize("body, want", D3_CASES)
def test_custom_role_resolves_to_the_old_path_snapshot(tmp_path, body, want):
    role = _custom_explorer(tmp_path, body)
    snap = resolve(role, role_profile_name(role), "normal", "none")
    assert snap.general_shell is want["shell"]
    assert snap.workspace_write is want["workspace"]
    assert tuple(snap.read_tools) == want["read_tools"]
    assert snap.code_tool is want["code_tool"]
    assert tuple(snap.board_ops) == want["board_ops"]
    assert tuple(snap.memory_ops) == want["memory_ops"]
    assert snap.tool_surface == want["tool_surface"]
    assert snap.claude_tools is not None, "resolve() carries no Claude --tools list (P2c: translated at load)"
    assert snap.claude_allowed is not None, "resolve() carries no Claude --allowed-tools list (P2c)"
    assert tuple(snap.claude_tools) == want["claude_tools"]
    assert tuple(snap.claude_allowed) == want["claude_allowed"]


@pytest.mark.parametrize("body", [
    "allowed: ['Read --dangerously-skip']\n",   # a space, then a long option
    "tools: ['Read,--output=x']\n",             # a comma, then a long option
    "allowed: ['Bash(echo a)--x']\n",           # text after the closing parenthesis
])
def test_an_out_of_grammar_rule_is_still_refused_when_translated(tmp_path, body):
    with pytest.raises(ValueError):
        role = _custom_explorer(tmp_path, body)
        resolve(role, role_profile_name(role), "normal", "none")


# -- D4: effective() has no runtime branch; the runner does not call it ---------------------------

def _tree(path: Path):
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _mentions_runtime(node) -> bool:
    return any(isinstance(n, ast.Name) and n.id == "runtime" for n in ast.walk(node))


def test_sandbox_has_no_with_claude_overrides():
    if not SANDBOX_PY.exists():
        return
    names = {n.name for n in ast.walk(_tree(SANDBOX_PY)) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
    assert "_with_claude_overrides" not in names, "core/sandbox.py still defines _with_claude_overrides (P2c)"


def test_effective_has_no_runtime_branch():
    if not SANDBOX_PY.exists():
        return
    effective = [n for n in _tree(SANDBOX_PY).body if isinstance(n, ast.FunctionDef) and n.name == "effective"]
    if not effective:
        return
    offending = []
    for node in ast.walk(effective[0]):
        if isinstance(node, ast.Compare) and _mentions_runtime(node):
            offending.append(node.lineno)
        if isinstance(node, ast.If) and _mentions_runtime(node.test):
            offending.append(node.lineno)
    assert not offending, f"effective() still branches on runtime at line(s) {offending} (P2c)"


def test_runner_does_not_call_effective():
    calls = []
    for node in ast.walk(_tree(RUNNER_PY)):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else None
            if name == "effective":
                calls.append(node.lineno)
    assert not calls, f"agents/runner.py still calls effective at line(s) {calls} (P2c)"
