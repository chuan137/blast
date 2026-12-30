"""Runtime adapters: how one agent CLI is started and how its output is read
(docs/design/domain-plugins-and-iceberg.md section 3.2).

A role builds its command through a runtime, and the runner parses the process output through
the same runtime, so the runner only ever sees one normalised result dict::

    session_id, is_error, subtype, result, usage, total_cost_usd, modelUsage

(the keys of Claude Code's ``--output-format json`` result, which ``runner._usage``,
``runner._models`` and ``runner.comment_ok`` read). ``runtime_for(model)`` picks the runtime
from a model name: ``codex`` (or ``codex:<model>``) runs on ``CodexRuntime``, ``copilot`` (or
``copilot:<model>``) on ``CopilotRuntime``, everything else on
``ClaudeRuntime``.

Besides the command and the parser a runtime says where its process starts (``spawn_cwd``), what
its environment needs (``prepare_env``), who its runs write as (``author``) and whether its usage
is cumulative per session (``cumulative_usage``) and whether its cost is estimated from tokens
(``estimates_cost``: Codex, at ``CODEX_RATES``).

Capture is three separate capabilities: ``wraps_capture`` (the command runs under ``blast wrap``),
``transcript_progress`` (the progress sidecar can read its transcript) and ``recovers_usage`` (the
capture proxy can restore or correct its usage). ``decoder()`` is the fourth choice: an
``EventDecoder`` for a runtime whose stdout is a stream of JSON events, None for one whose result is
parsed from the finished output. ``streaming(cmd)`` is the command that native collection
(``blast.agents.collect``) can read line by line, None for a runtime or command it cannot.
"""
from __future__ import annotations

import glob
import json
import os
import re
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Mapping, Optional, Tuple, Union

from dataclasses import replace

from ..policy.home_policy import THROUGH_TOOLS
from ..policy.engine import _narrowed, _role_profile
from ..policy import (GIT_BOARD_OPS, MEMORY_READ, PermissionSnapshot, load_profile, profile_capabilities, role_profile_name, SCOPED_READS, claude_command_lists, claude_mcp_rules, scoped_grant, scoped_tools,
                      split_claude_rules)
from ..policy.lists import _ANY_SKILL
from ..policy.runtime_sandbox import (is_claude_full_model, is_proxy_model, load_runtime_sandbox,
                                       runtime_name_for)
from .model_catalog import discover_claude_aliases, discover_codex_best, wire_models_for
from .skills import role_plugin, skill_settings
from .wire import ANTHROPIC_WIRE, CODEX_WIRE, claude_credentials, codex_credentials

if TYPE_CHECKING:  # runner imports this module
    from .runner import RunContext

# The child loads none of the caller's Claude Code setup: no MCP servers of theirs, no user settings,
# plugins, hooks or CLAUDE.md (only the project's own settings and CLAUDE.md). The only skills are the
# harness's role skills (``blast.agents.skills``): ``build_command`` switches every other one off.
ISOLATION = ["--strict-mcp-config", "--setting-sources", "project"]
CLAUDE_MODELS = ("haiku", "sonnet", "opus")
_SRT_SCRIPT_NOTE = (
    "\n\nTemporary scripts: write scratch scripts under $BLAST_SCRATCH and run them through an "
    "interpreter (python, bash, sh, node); direct ./script execution in scratch is blocked by the sandbox."
)
COMPACT_INSTRUCTIONS = ("Keep every fact, decision, number and file path verbatim, every action already taken "
                        "with its result, and all unfinished work. Drop log and tool output filler.")


def _declared_srt(name: str) -> bool:
    """Whether ``blast/policy/runtimes.yaml`` gives the runtime ``name`` any SRT capability."""
    return load_runtime_sandbox()[name].srt != "none"


# What the scoped tools' server needs from the run's environment.
SCOPED_ENV = ("BLAST_HOME", "BLAST_PROJECT", "BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM",
              "BLAST_RUN_ID", "BLAST_TURN", "BLAST_GATEWAY_SOCKET", "BLAST_GATEWAY_TOKEN")


def scoped_server(ctx: "RunContext", policy: "PermissionSnapshot", grant: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """The ``command`` and ``args`` of the run's scoped tools (tools_mcp.py), the same on every runtime.
    ``grant`` is what the adapter maps from the snapshot (``scoped_grant`` of it when not given)."""
    grant = dict(grant if grant is not None else scoped_grant(policy))
    if policy.isolation == "srt":
        grant["isolation"] = "srt"
    return {"command": sys.executable,
            "args": ["-I", "-B", str(Path(__file__).resolve().with_name("tools_mcp.py")),
                     str(ctx.cwd), json.dumps(grant)]}


def refuse_project_read_denials(cwd: Path) -> None:
    """The scoped tools do not apply the project's own ``Read`` deny rules, so a restricted run
    in a project that has any refuses to start rather than read what the project forbids."""
    for name in ("settings.json",):  # the only source `--setting-sources project` loads
        try:
            data = json.loads((Path(cwd) / ".claude" / name).read_text())
            deny = data.get("permissions", {}).get("deny", []) if isinstance(data, dict) else []
        except FileNotFoundError:
            continue
        except (OSError, ValueError, AttributeError):
            raise ValueError(f"project settings .claude/{name} cannot be read: refusing to start without "
                             "the project's read rules") from None
        if not isinstance(deny, list):
            raise ValueError(f".claude/{name}: permissions.deny is not a list")
        for rule in deny:
            if not isinstance(rule, str) or rule.split("(")[0].strip() in ("Read", "Grep", "Glob", "Edit"):
                raise ValueError(f"project rule {rule!r} in .claude/{name} limits reads, and the scoped tools "
                                 "cannot apply it: refusing to start")


# -- the adapters: each maps a ``PermissionSnapshot`` to launch values, and nothing else ----------------
# ``blast.policy.resolve`` decided the permissions; a mapping here reads the snapshot's fields only.

def claude_tool_lists(policy: "PermissionSnapshot") -> Tuple[List[str], List[str]]:
    """Claude's ``--tools`` and ``--allowed-tools`` of ``policy``: without a general shell there
    is no ``Bash`` and no read tool of Claude's own (no path check confines those to the repository);
    the scoped MCP tools stand for them and for Blast's commands. A role's own lists are already in
    ``claude_tools``/``claude_allowed`` (``resolve`` lowered them)."""
    if policy.claude_tools is not None and policy.claude_allowed is not None:
        allowed = list(policy.claude_allowed)
        if policy.tool_surface == "mcp":  # the scoped server's tools are the only way to the board and repository
            allowed += [rule for rule in claude_mcp_rules(policy) if rule not in allowed]
        return list(policy.claude_tools), allowed
    tools, allowed = claude_command_lists(policy)
    if policy.general_shell:
        return tools, allowed
    tools = [t for t in tools[1:] if t not in SCOPED_READS]
    return tools, claude_mcp_rules(policy) + tools


def claude_skill_lists(tools: Any, allowed: Any, plugin: bool) -> Tuple[List[str], List[str]]:
    """Claude's lists for a run with (``plugin``) or without skills of its own. ``Skill`` is offered
    with them but never allowed bare: that rule lets a skill's own ``allowed-tools`` run commands the
    role may not (a plain skill runs without any rule)."""
    tools = split_claude_rules(tools)
    if plugin and "Skill" not in tools:
        tools.append("Skill")
    return tools, [rule for rule in split_claude_rules(allowed) if not _ANY_SKILL.fullmatch(rule)]


def claude_launch(policy: "PermissionSnapshot") -> Tuple[List[str], List[str], Optional[Dict[str, Any]], str]:
    """What a Claude command takes of ``policy``: ``--tools``, ``--allowed-tools``, the scoped tools'
    grant (None: Claude's own tools) and the note appended to the system prompt (``""`` for those)."""
    tools, allowed = claude_tool_lists(policy)
    scoped = policy.tool_surface == "mcp"
    return tools, allowed, scoped_grant(policy) if scoped else None, scoped_note(policy) if scoped else ""


def codex_launch(policy: "PermissionSnapshot") -> Dict[str, Any]:
    """What a Codex command takes of ``policy``: the sandbox mode, whether the shell tool is on, the
    writable roots (names under the home) and the scoped tools' grant. A run without a shell has no
    git of its own, so its scoped tools carry no commit or merge, and it needs no scratch or
    writable home root (the board is written by the scoped tools, outside this sandbox)."""
    shellless = not policy.general_shell and policy.isolation != "srt"
    # A snapshot that still holds a scratch is the runtime-free one from ``resolve``: this reduces it.
    reduced = shellless and policy.scratch_write
    scratch = policy.scratch_write and not reduced
    sandbox = "workspace-write" if scratch or policy.workspace_write else "read-only"
    grant = None
    if policy.tool_surface == "mcp":
        grant = scoped_grant(policy)
        if shellless:
            grant["board_ops"] = tuple(op for op in grant["board_ops"] if op not in GIT_BOARD_OPS)
    return {"sandbox": sandbox, "shell_tool": policy.general_shell,
            "writable_roots": [] if reduced else list(policy.blast_home.write), "mcp_grant": grant}


def claude_view(role: Any, policy: "PermissionSnapshot", plugin: bool) -> "PermissionSnapshot":
    """The snapshot a Claude run records: ``policy`` with the final Claude lists (and ``Skill`` for a run
    with skills of its own)."""
    if policy.isolation == "srt" and ("explorer" not in (role_profile_name(role), getattr(role, "name", None)) or policy.workspace_write
                                      or policy.tool_surface != "mcp"):
        raise ValueError("SRT isolation is unavailable for claude except for a read-only explorer "
                         "(writing roles and sub-agents are not qualified)")
    if policy.isolation == "srt":
        offered = {*(policy.claude_tools or ()), *(policy.claude_allowed or ())}
        spawns = sorted(n for n in offered if n.split("(")[0] in ("Agent", "Task"))
        if spawns:
            raise ValueError(f"SRT isolation for claude runs no sub-agent (not qualified): {', '.join(spawns)}")
    tools, allowed = claude_skill_lists(*claude_tool_lists(policy), plugin)
    return replace(policy, claude_tools=tuple(tools), claude_allowed=tuple(allowed))


def codex_view(role: Any, policy: "PermissionSnapshot", plugin: bool) -> "PermissionSnapshot":
    """The snapshot a Codex run records: what ``codex_launch`` takes, stated as fields."""
    if policy.general_shell or policy.isolation == "srt":
        return policy
    return replace(policy, board_ops=tuple(op for op in policy.board_ops if op not in GIT_BOARD_OPS),
                   blast_home=THROUGH_TOOLS, scratch_write=False)


def copilot_view(role: Any, policy: "PermissionSnapshot", plugin: bool) -> "PermissionSnapshot":
    return widened_reviewer(role, policy)


def external_view(role: Any, policy: "PermissionSnapshot", plugin: bool) -> "PermissionSnapshot":
    """A person's claimed session: no worker questions or delegation, plus its chat and claim."""
    policy = widened_reviewer(role, policy)
    ops = tuple(op for op in policy.board_ops if op not in ("ask", "yield"))
    return replace(policy, board_ops=ops + ("chat", "claim"))


def widened_reviewer(role: Any, policy: "PermissionSnapshot") -> "PermissionSnapshot":
    """A reviewer's snapshot for a session that is not a scoped-tools run (a person's claimed session,
    a runtime without them): the read-only grant instead of the reviewer's scoped verbs."""
    if policy.profile == "comment" or profile_capabilities(_role_profile(role, role_profile_name(role))) != "reviewer":
        return policy
    return _narrowed(replace(policy, memory_ops=MEMORY_READ, board_ops=load_profile("read-only").board_ops),
                     role.sandbox)


def scoped_note(policy: "PermissionSnapshot") -> str:
    """Explain MCP access independently of shell access."""
    if policy.general_shell:
        note = "\nYour shell is available. "
    else:
        note = ("\nUse the blast MCP tools only. You have no shell: a command these instructions write as "
                "`blast ...` is a tool call. ")
    usage = {"read": "read(path)", "search": "search(pattern, glob)", "glob": "glob(pattern)"}
    reads = [usage[n] for n in scoped_tools(scoped_grant(policy)) if n in SCOPED_READS.values()]
    if reads:
        note += f"Read repository paths with {', '.join(reads)}. "
    note += ("For blast bb calls use board(args, stdin), omitting blast bb from the argument array. "
             "Pass form documents as stdin with --form -.")
    if "report" in policy.board_ops and "yield" in policy.board_ops:
        note += " --flow - and --items - read their JSON from stdin too."
    if "ask" in policy.board_ops:
        note += " For ask, pass --questions - and the JSON array of questions in stdin."
    if policy.memory_ops:
        note += " For blast mem query use mem(query)."
    if policy.code_tool:
        note += " For blast code use git(args)."
    return note


class EventDecoder:
    """Builds one run's result from its JSON events, a line at a time, so the output need not be kept."""

    def __init__(self) -> None:
        self.events = 0
        self.resume_named = False  # stderr said "resume", possibly before the tail that is kept
        self._stderr_end = b""

    def feed_stderr(self, data: bytes) -> None:
        window = self._stderr_end + data.lower()
        self.resume_named = self.resume_named or b"resume" in window
        self._stderr_end = window[-(len(b"resume") - 1):]

    def feed(self, line: str) -> None:
        line = line.strip()
        if not line.startswith("{"):
            return
        try:
            ev = json.loads(line)
        except (ValueError, RecursionError):
            return
        if not isinstance(ev, dict):
            return
        try:
            self.event(ev)
        except (AttributeError, TypeError, ValueError):
            return  # an event of an unexpected shape is skipped, like a line that is not JSON
        self.events += 1

    def decode(self, stdout: Optional[str], stderr: Optional[str], returncode: Optional[int]) -> Dict[str, Any]:
        """The result of output that is already complete."""
        for line in (stdout or "").split("\n"):
            self.feed(line)
        return self.result(stdout, stderr, returncode)

    def event(self, ev: Dict[str, Any]) -> None:
        raise NotImplementedError

    def observed(self) -> Dict[str, Any]:
        """The ``session_id`` and ``usage`` seen so far: what an interrupted run keeps."""
        raise NotImplementedError

    def result(self, stdout: Optional[str], stderr: Optional[str], returncode: Optional[int]) -> Dict[str, Any]:
        """The normalised result; ``stdout`` (possibly only its tail) is quoted by a failure."""
        raise NotImplementedError


class ClaudeRuntime:
    """``claude -p``: one JSON result object on stdout, a Stop hook passed with ``--settings``."""
    name = "claude"
    default_bin = "claude"
    cumulative_usage = False  # the result's usage is this run's; its total_cost_usd is the session's
    wraps_capture = True      # its turns go through ``blast wrap``
    transcript_progress = True
    recovers_usage = True     # by the capture proxy
    estimates_cost = False    # its result carries a dollar figure
    isolated_native = True    # no capture proxy under SRT: its stdout events are its only usage record
    supports_srt = _declared_srt("claude")  # which roles: ``runtime_sandbox.srt_refusal``
    reads_claude_lists = True  # ``tools``/``allowed`` of a role are its Claude lists
    view = staticmethod(lambda role, policy, plugin: claude_view(role, policy, plugin))

    # -- what an isolated run (agents/isolation.py) needs of a runtime ---------------------------
    label = "Claude"
    wire = ANTHROPIC_WIRE
    model_hint = "a full model id such as claude-opus-5-5, with isolation: srt"
    # The login is a ``claude setup-token`` token: CLAUDE_CODE_OAUTH_TOKEN in the project env or the
    # host env, else this 0600 file in the blast home. Never the Keychain, never an API key.
    # Alternatively a project may route an isolated run through its own loopback proxy by giving a
    # loopback http ANTHROPIC_BASE_URL together with an ANTHROPIC_AUTH_TOKEN bearer; the gateway's
    # fixed-upstream guard (only a loopback http fake may replace api.anthropic.com) still applies.
    TOKEN_ENV = "CLAUDE_CODE_OAUTH_TOKEN"
    TOKEN_FILE = "claude-oauth-token"
    PROXY_URL_ENV = "ANTHROPIC_BASE_URL"
    PROXY_TOKEN_ENV = "ANTHROPIC_AUTH_TOKEN"
    _LOOPBACK = ("127.0.0.1", "localhost", "::1")

    @classmethod
    def _project_proxy(cls, ctx: "RunContext") -> Optional[Tuple[str, str]]:
        """A project's own loopback proxy for this run: ``(base_url, token)`` when the project env
        gives BOTH a loopback ``http`` ANTHROPIC_BASE_URL and a non-empty ANTHROPIC_AUTH_TOKEN, else
        None (first-party subscription login). A non-loopback or non-http base_url yields None, so
        the run safely falls back to the first-party path rather than routing a bearer off the host."""
        from ..setup.projects import project_env
        from urllib.parse import urlsplit
        env = project_env(Path(ctx.home).resolve(), ctx.project)
        base_url, token = env.get(cls.PROXY_URL_ENV), env.get(cls.PROXY_TOKEN_ENV)
        if not base_url or not token or not token.strip():
            return None
        target = urlsplit(base_url)
        if target.scheme != "http" or target.hostname not in cls._LOOPBACK:
            return None
        return base_url, token

    @staticmethod
    def model_arg(model: Optional[str]) -> Optional[str]:
        """The explicit full model id (``claude-opus-5-5`` or ``claude-sonnet-latest[1m]``), or None for
        an alias such as ``opus``: the gateway allows the id the client sends, and an alias is resolved
        by the client."""
        return model if is_claude_full_model(model) else None

    @classmethod
    def resolve_isolated_model(cls, ctx: "RunContext",
                               model: Optional[str]) -> Optional[Tuple[str, Tuple[str, ...]]]:
        """Resolve ``model`` (including Claude family aliases, project-env/proxy best matches, and
        loopback proxy custom ids) for SRT. Returns ``(cli_model, wire_models)`` or None."""
        from ..setup.projects import project_env
        env = project_env(Path(ctx.home).resolve(), ctx.project)
        has_proxy = cls._project_proxy(ctx) is not None
        if model in ("haiku", "sonnet", "opus"):
            resolved = discover_claude_aliases(env, query_proxy=True).get(model)
            if resolved:
                return resolved, wire_models_for("claude", resolved)
            return model, (f"claude-{model}-*",)
        if not (is_claude_full_model(model) or (has_proxy and is_proxy_model(model))):
            return None
        return model, wire_models_for("claude", model)

    @classmethod
    def locate(cls) -> Optional[Path]:
        """The real executable: ``claude`` is a symbolic link to a versioned file, resolved now."""
        found = shutil.which(cls.default_bin)
        return Path(found).resolve() if found else None

    @classmethod
    def login_paths(cls, ctx: "RunContext") -> List[Path]:
        return [Path(ctx.home).resolve() / cls.TOKEN_FILE]

    @classmethod
    def credential_loader(cls, ctx: "RunContext") -> Callable[[], Any]:
        from ..setup.projects import project_env
        proxy = cls._project_proxy(ctx)
        if proxy is not None:
            # The loopback proxy authenticates with the project's own bearer; no OAuth file needed.
            return claude_credentials(env={cls.PROXY_TOKEN_ENV: proxy[1]})
        env = {k: v for k, v in {**os.environ, **project_env(Path(ctx.home).resolve(), ctx.project)}.items()
               if k == cls.TOKEN_ENV and v}
        return claude_credentials(cls.login_paths(ctx)[0], env=env)

    @classmethod
    def upstream(cls, ctx: "RunContext") -> Optional[str]:
        """The upstream URL an isolated run forwards to, or None for the first-party default. A
        project's loopback proxy base_url is joined to the wire path (Anthropic clients POST
        ``/v1/messages``), so requests reach e.g. ``http://localhost:6655/anthropic/v1/messages``."""
        proxy = cls._project_proxy(ctx)
        if proxy is None:
            return None
        from urllib.parse import urljoin
        # ``urljoin`` needs the base to end in ``/`` and the path to be relative, so the project's
        # mount prefix (``/anthropic/``) is kept rather than replaced by the wire's absolute path.
        base = proxy[0] if proxy[0].endswith("/") else proxy[0] + "/"
        return urljoin(base, cls.wire.path.lstrip("/"))

    @staticmethod
    def runtime_reads(binary: Path) -> List[Path]:
        return [binary]  # the one native file, not its directory

    @staticmethod
    def helpers(binary: Path) -> Tuple[Path, ...]:
        return ()

    @classmethod
    def prepare_home(cls, ctx: "RunContext") -> Path:
        home = Path(ctx.scratch) / "home"
        home.mkdir(parents=True, exist_ok=True)
        return home

    @classmethod
    def transcript_source(cls, ctx: "RunContext") -> Tuple[Path, str]:
        """Where an isolated run keeps its session transcripts, and the file names that are one."""
        return Path(ctx.scratch) / "home" / ".claude" / "projects", "*.jsonl"

    @classmethod
    def isolated_env(cls, ctx: "RunContext") -> Dict[str, str]:
        return {"CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1", "DISABLE_TELEMETRY": "1",
                "DISABLE_AUTOUPDATER": "1"}

    @staticmethod
    def client_env(base_url: str, token: str) -> Dict[str, str]:
        """The client's gateway settings: the run bearer only, never the OAuth token."""
        return {"ANTHROPIC_BASE_URL": base_url, "ANTHROPIC_AUTH_TOKEN": token}

    @staticmethod
    def wrap_command(cmd: List[str], binary: str, base_url: str, token_env: str) -> List[str]:
        """``cmd`` with the resolved executable. Permissions stay as built (``dontAsk``): Claude has no
        inner sandbox to turn off."""
        if not cmd or not Path(cmd[0]).name.startswith("claude"):
            raise ValueError("unexpected Claude command")
        return [binary, *cmd[1:]]

    @staticmethod
    def author(author: str) -> str:
        return author

    @staticmethod
    def spawn_cwd(ctx: "RunContext") -> str:
        """The checkout; under SRT the scratch (the checkout is unreadable there, read via MCP)."""
        if ctx.policy is not None and ctx.policy.isolation == "srt" and getattr(ctx, "scratch", None):
            return str(ctx.scratch)
        return ctx.cwd

    @staticmethod
    def prepare_env(ctx: "RunContext", env: Dict[str, str]) -> Dict[str, str]:
        return env

    @staticmethod
    def prompt_of(cmd: List[str]) -> Optional[str]:
        """The verbatim ``-p <prompt>`` argument of a built command, if present."""
        for i, arg in enumerate(cmd[:-1]):
            if arg in ("-p", "--print") and not cmd[i + 1].startswith("--"):
                return cmd[i + 1]
        return None

    @staticmethod
    def stop_hook(command: str) -> Dict[str, Any]:
        """The hook settings that run ``command`` when the agent stops."""
        return {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command, "timeout": 30}]}]}}

    @staticmethod
    def hook_args(hook: Dict[str, Any]) -> List[str]:
        return ["--settings", json.dumps(hook)]

    def build_command(self, ctx: "RunContext", *, prompt: str, system: str, tools: str, allowed: List[str],
                      hook: Dict[str, Any], model: Optional[str], bin: Optional[str] = None,
                      max_budget_usd: Optional[float] = None) -> List[str]:
        srt = ctx.policy is not None and ctx.policy.isolation == "srt"
        # Under SRT: the plugin is the run root's copy (``isolation.prepare``), and no Stop hook or skill
        # settings (a hook runs through a shell the sandbox does not allow, so it would silently never
        # fire; measured, probe-1 §2).
        plugin = getattr(ctx, "plugin", None) if srt else role_plugin(ctx.home, ctx.project, ctx.task, ctx.role, ctx.skill_dirs)
        scoped: List[str] = []
        if ctx.policy is not None:
            _, _, grant, note = claude_launch(ctx.policy)
            if grant is not None:
                if {"read", "search", "glob", "git"} & set(scoped_tools(grant)):
                    refuse_project_read_denials(ctx.cwd)
                server = {"type": "stdio", **scoped_server(ctx, ctx.policy, grant)}
                scoped = ["--mcp-config", json.dumps({"mcpServers": {"blast": server}})]
                system += note
        extra = getattr(ctx, "extra_reads", ()) if srt else ()
        if extra:
            system += ("\n\nExtra read-only paths you may read (outside the checkout; writing there fails): "
                       + ", ".join(str(p) for p in extra))
        if srt and ctx.policy.general_shell:
            system += _SRT_SCRIPT_NOTE
        cmd = [
            bin or self.default_bin, "-p", prompt,
            "--output-format", "json",
            *ISOLATION,
            *(["--plugin-dir", str(plugin)] if plugin is not None else []),
            *([] if srt else self.hook_args({**hook, **skill_settings(ctx.cwd)})),
            *scoped,
            "--tools", tools,
            *(["--allowed-tools", *allowed] if allowed else []),  # a bare flag would take the next one
            "--permission-mode", "dontAsk",  # anything not allowed is denied, never prompted
            "--append-system-prompt", system,
        ]
        cmd += ["--resume", ctx.session_id] if ctx.resume else ["--session-id", ctx.session_id]
        if model:
            cmd += ["--model", model]
        if ctx.effort:
            cmd += ["--effort", ctx.effort]
        if max_budget_usd:
            cmd += ["--max-budget-usd", f"{max_budget_usd:g}"]
        return cmd

    def compact_command(self, sid: str, model: Optional[str]) -> List[str]:
        """``/compact`` on session ``sid``; only the event stream says whether it worked."""
        return [self.default_bin, "-p", f"/compact {COMPACT_INSTRUCTIONS}", "--resume", sid,
                "--output-format", "stream-json", "--verbose", *ISOLATION,
                "--tools", "", "--permission-mode", "dontAsk", *(["--model", model] if model else [])]

    @staticmethod
    def parse_compaction(stdout: Optional[str], stderr: Optional[str],
                         returncode: Optional[int]) -> Dict[str, Any]:
        """``ok`` when the process exited 0 and reported ``compact_result: success``; ``before`` and
        ``after`` are its token counts, when reported."""
        out: Dict[str, Any] = {"ok": False, "returncode": returncode, "error": (stderr or "")[-500:]}
        success = False
        for line in (stdout or "").splitlines():
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            success = success or event.get("compact_result") == "success"
            meta = event.get("compact_metadata")
            if isinstance(meta, dict):
                out.update({key: meta[name] for key, name in (("before", "pre_tokens"), ("after", "post_tokens"))
                            if isinstance(meta.get(name), int)})
        out["ok"] = success and returncode == 0
        return out

    @staticmethod
    def streaming(cmd: List[str]) -> Optional[List[str]]:
        """``cmd`` with its events streamed, for native collection; None when it asks for no JSON."""
        for i, arg in enumerate(cmd[:-1]):
            if arg == "--output-format" and cmd[i + 1] == "json":
                return [*cmd[:i + 1], "stream-json", "--verbose",
                        "--include-partial-messages", *cmd[i + 2:]]
        return None

    @staticmethod
    def decoder(streaming: bool = False, requires_mcp: bool = False) -> Optional["EventDecoder"]:
        return ClaudeDecoder() if streaming else None  # ``--output-format json``: one object at the end

    @staticmethod
    def parse_result(stdout: Optional[str], stderr: Optional[str], returncode: Optional[int]) -> Dict[str, Any]:
        """The finished process's result: its one JSON object (marked ``is_error`` on a nonzero exit,
        with stderr as the result when it has none), or an error result carrying the output tail.
        ``resume_failed``: the session to resume does not exist."""
        if returncode not in (0, None) and "no conversation found with session id" in (stderr or "").lower():
            return {"is_error": True, "subtype": "resume_failed", "result": stderr[-2000:]}
        try:
            res = json.loads(stdout or "")
            if isinstance(res, dict):
                if returncode != 0:
                    res = {**res, "is_error": True, "subtype": res.get("subtype") or f"exit_{returncode}"}
                if stderr and not res.get("result"):
                    res = {**res, "result": stderr[-2000:]}
                return res
        except (TypeError, ValueError):
            pass
        return {"is_error": True, "subtype": f"exit_{returncode}",
                "result": (stderr or stdout or "")[-2000:]}


class ClaudeDecoder(EventDecoder):
    """``claude -p --output-format stream-json``: the last ``result`` event is what ``json`` would have
    printed. An interrupted run keeps its session id; its usage comes from the usage records."""

    def __init__(self) -> None:
        super().__init__()
        self.sid: Optional[str] = None
        self.final: Optional[Dict[str, Any]] = None

    def event(self, ev: Dict[str, Any]) -> None:
        if isinstance(ev.get("session_id"), str) and ev["session_id"]:
            self.sid = ev["session_id"]
        if ev.get("type") == "result":
            self.final = ev

    def observed(self) -> Dict[str, Any]:
        return {"session_id": self.sid} if self.sid else {}

    def result(self, stdout: Optional[str], stderr: Optional[str], returncode: Optional[int]) -> Dict[str, Any]:
        if self.final is not None:
            return ClaudeRuntime.parse_result(json.dumps(self.final), stderr, returncode)
        return {**self.observed(), **ClaudeRuntime.parse_result("", stderr or stdout, returncode)}


CLAUDE = ClaudeRuntime()


# -- Codex ------------------------------------------------------------------------------------

CODEX_MODEL = "codex"  # the alias: the local Codex's configured default model (``codex:<model>`` names one)
CODEX_SRT_MODEL = "codex-srt"  # ``codex-srt:<model>``: the same Codex, isolated by SRT
# Generated into every run's CODEX_HOME (rules-spike t68.21). A guardrail only: rules are token-prefix
# denylists that ``bash -c`` and friends bypass; the sandbox (scratch cwd, .git protected) is the boundary.
CODEX_RULES = (
    ("git", "commit"), ("git", "push"), ("git", "add"), ("rm",),
)
CODEX_RULES_FILE = "blast.rules"

# What a Codex run costs, ESTIMATED: Codex reports tokens only (``turn.completed.usage``), so the
# runner prices them with this table and marks the run's ``cost_usd`` estimated. USD per 1M tokens as
# (uncached input, cached input, output). The figures are list-price guesses that drift with the
# provider's pricing and the account's plan; ``$BLAST_HOME/settings.json`` ``codex_rates.*``
# (core/config.py) overrides them for every Codex model. A ``codex:<model>`` not listed here is priced
# at the bare ``codex`` row.
CODEX_RATES: Dict[str, Tuple[float, float, float]] = {
    "codex": (1.25, 0.125, 10.0),
    "codex:gpt-5": (1.25, 0.125, 10.0),
    "codex:gpt-5-codex": (1.25, 0.125, 10.0),
    "codex:gpt-5.1": (1.25, 0.125, 10.0),
    "codex:gpt-5.1-codex": (1.25, 0.125, 10.0),
    "codex:gpt-5-mini": (0.25, 0.025, 2.0),
    "codex:gpt-5.1-codex-mini": (0.25, 0.025, 2.0),
}
RATE_FIELDS = ("input", "cached_input", "output")


def is_codex_srt(model: Optional[str]) -> bool:
    """``codex-srt`` / ``codex-srt:<model>``: Codex run under SRT isolation."""
    return isinstance(model, str) and (model == CODEX_SRT_MODEL or model.startswith(CODEX_SRT_MODEL + ":"))


def codex_name(model: Optional[str]) -> Optional[str]:
    """``model`` with ``codex-srt`` read as ``codex``: the same model, priced the same."""
    return CODEX_MODEL + model[len(CODEX_SRT_MODEL):] if is_codex_srt(model) else model


def codex_rates(model: Optional[str], overrides: Optional[Mapping[str, float]] = None) -> Tuple[float, float, float]:
    """The (uncached input, cached input, output) USD per 1M tokens of ``model``: its ``CODEX_RATES`` row,
    else the bare ``codex`` row; each of ``overrides`` (``input`` / ``cached_input`` / ``output``) replaces its
    column."""
    row = CODEX_RATES.get(codex_name(model) or CODEX_MODEL) or CODEX_RATES[CODEX_MODEL]
    over = overrides or {}
    return tuple(float(over[f]) if isinstance(over.get(f), (int, float)) and not isinstance(over.get(f), bool)
                 else row[i] for i, f in enumerate(RATE_FIELDS))  # type: ignore[return-value]


def codex_cost(usage: Mapping[str, int], rates: Tuple[float, float, float]) -> float:
    """The estimated USD of ``usage`` (the runner's ``in`` / ``cache_read`` / ``out`` token counts, ``in``
    being uncached input) at ``rates``."""
    rin, rcached, rout = rates
    return round((usage.get("in", 0) * rin + usage.get("cache_read", 0) * rcached
                  + usage.get("out", 0) * rout) / 1_000_000, 10)


def _toml(value: Any) -> str:
    """``value`` as a TOML inline value, for a ``codex -c key=value`` override."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value)  # a TOML basic string: JSON's escapes are TOML's
    if isinstance(value, Mapping):
        return "{" + ", ".join(f"{k} = {_toml(v)}" for k, v in value.items()) + "}"
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(_toml(v) for v in value) + "]"
    raise TypeError(f"no TOML form for {type(value).__name__}")


def codex_rules() -> str:
    """The execpolicy rules file of a Codex run: forbid committing, pushing, staging and ``rm``."""
    return "".join(
        f"prefix_rule(pattern={json.dumps(list(p))}, decision=\"forbidden\", "
        f"justification={json.dumps('blast: ' + ' '.join(p) + ' is not allowed in a blast run')})\n"
        for p in CODEX_RULES)


class CodexRuntime:
    """``codex exec --json``: JSONL events on stdout, the Stop hook passed inline with ``-c hooks.Stop``.

    Every run starts in a scratch directory inside BLAST_HOME (``run_dir``); the repository is read
    by absolute path. The permissions of the command come from ``ctx.policy`` alone (``build_command``):
    a run with a shell gets the ``workspace-write`` sandbox with the policy's BLAST_HOME grants as
    extra writable roots (board-write option (c), spike t68.10); a run without one gets ``read-only``,
    no shell and the scoped MCP tools (tools_mcp.py), which write the board from outside the
    sandbox. ``CODEX_HOME`` is ``<run dir>/codex_home`` with the generated rules and a symlink to the
    user's ``auth.json``; the same dir on resume, since Codex keeps its sessions there. An isolated
    run (agents/isolation.py) gets the rules only: no login link, and the model is reached through the
    host's auth gateway."""
    name = "codex"
    default_bin = "codex"
    cumulative_usage = True  # turn.completed usage is the thread's total so far (measured, t68.2)
    wraps_capture = transcript_progress = recovers_usage = False
    estimates_cost = True    # tokens only: the runner prices them at ``codex_rates`` (an estimate)
    supports_srt = _declared_srt("codex")
    reads_claude_lists = False
    view = staticmethod(lambda role, policy, plugin: codex_view(role, policy, plugin))

    @staticmethod
    def rates(model: Optional[str], overrides: Optional[Mapping[str, float]] = None) -> Tuple[float, float, float]:
        return codex_rates(model, overrides)

    @staticmethod
    def estimate_cost(usage: Mapping[str, int], rates: Tuple[float, float, float]) -> float:
        return codex_cost(usage, rates)

    @staticmethod
    def author(author: str) -> str:
        """``claude-reviewer`` -> ``codex-reviewer``."""
        return "codex-" + author[len("claude-"):] if author.startswith("claude-") else author

    @staticmethod
    def model_arg(model: Optional[str]) -> Optional[str]:
        """The ``-m`` of ``model``: none for the bare ``codex`` alias, ``M`` for ``codex:M``."""
        _, _, m = (model or "").partition(":")
        return m or None

    @classmethod
    def resolve_isolated_model(cls, ctx: "RunContext",
                               model: Optional[str]) -> Optional[Tuple[str, Tuple[str, ...]]]:
        """Resolve ``model`` for SRT; bare ``codex`` (not ``codex-srt``) reads ``config.toml`` or cache."""
        m = cls.model_arg(model)
        if not m and model == CODEX_MODEL:
            from ..setup.projects import project_env
            env = project_env(Path(ctx.home).resolve(), ctx.project)
            resolved = discover_codex_best(env)
            m = cls.model_arg(resolved) if resolved else None
        if not m:
            return None
        return f"codex:{m}", (m,)

    # -- what an isolated run (agents/isolation.py) needs of a runtime ---------------------------
    label = "Codex"
    wire = CODEX_WIRE

    @classmethod
    def locate(cls) -> Optional[Path]:
        """The real executable (symbolic links resolved), or None when it is not on PATH."""
        found = shutil.which(cls.default_bin)
        return Path(found).resolve() if found else None

    @classmethod
    def login_paths(cls, ctx: "RunContext") -> List[Path]:
        """The host login files: never readable by the child, and checked against its grants."""
        from ..setup.projects import project_env
        user = (project_env(Path(ctx.home).resolve(), ctx.project).get("CODEX_HOME")
                or os.environ.get("CODEX_HOME") or Path.home().resolve() / ".codex")
        return [(Path(user).expanduser() / "auth.json").resolve()]

    @classmethod
    def credential_loader(cls, ctx: "RunContext") -> Callable[[], Any]:
        return codex_credentials(cls.login_paths(ctx)[0])

    @staticmethod
    def runtime_reads(binary: Path) -> List[Path]:
        """The install directory of a release or npm package layout, else the binary's own directory."""
        package = binary.parent.parent
        if binary.parent.name == "bin" and (package.parent.name == "releases" or (package / "package.json").is_file()):
            return [package]
        return [binary.parent]

    @staticmethod
    def helpers(binary: Path) -> Tuple[Path, ...]:
        """Executables the runtime starts itself; they may be run by the sandbox."""
        found = (binary.with_name(n) for n in ("codex-code-mode-host", "codex-exec-server"))
        return tuple(h for h in found if h.is_file() and not h.is_symlink())

    @classmethod
    def prepare_home(cls, ctx: "RunContext") -> Path:
        """The runtime's home inside ``ctx.scratch``, holding what it may read and no login."""
        return cls.write_home(ctx)

    @classmethod
    def transcript_source(cls, ctx: "RunContext") -> Tuple[Path, str]:
        """Where an isolated run keeps its session transcripts, and the file names that are one."""
        return cls.codex_home(ctx) / "sessions", "rollout-*.jsonl"

    @classmethod
    def isolated_env(cls, ctx: "RunContext") -> Dict[str, str]:
        return {"CODEX_HOME": str(cls.codex_home(ctx))}

    @staticmethod
    def wrap_command(cmd: List[str], binary: str, base_url: str, token_env: str) -> List[str]:
        """``cmd`` as the sandbox runs it: the model provider is the run's gateway and the inner
        sandbox is off, because the outer Seatbelt profile is the one that holds."""
        cmd = list(cmd)
        if (not cmd or not Path(cmd[0]).name.startswith("codex") or cmd[1:2] != ["exec"]
                or cmd[2:3] == ["resume"] or cmd.count("-s") != 1):
            raise ValueError("unexpected Codex exec command")
        index = cmd.index("-s") + 1
        if cmd[index:index + 1] != ["workspace-write"]:
            raise ValueError("unexpected Codex sandbox mode")
        cmd[index] = "danger-full-access"
        provider = {"name": "blast", "base_url": base_url, "wire_api": "responses", "env_key": token_env}
        overrides = ['model_provider="blast"', "model_providers.blast.requires_openai_auth=false",
                     *(f"model_providers.blast.{k}={json.dumps(v)}" for k, v in provider.items())]
        cmd[0:2] = [binary, "exec", *(a for o in overrides for a in ("-c", o))]
        return cmd

    @staticmethod
    def persistent_run_dir(home: Path, project: str, task: str, role: str) -> Path:
        return Path(home).resolve() / "runs" / project / task / role

    @classmethod
    def run_dir(cls, ctx: "RunContext") -> Path:
        """The run's scratch cwd: one per task and role, so every session of the role on the task
        (a comment turn resuming an item's) finds its CODEX_HOME."""
        return getattr(ctx, "scratch", None) or cls.persistent_run_dir(ctx.home, ctx.project, ctx.task, ctx.role)

    @classmethod
    def codex_home(cls, ctx: "RunContext") -> Path:
        return cls.run_dir(ctx) / "codex_home"

    @classmethod
    def spawn_cwd(cls, ctx: "RunContext") -> str:
        return str(cls.run_dir(ctx))

    @classmethod
    def _call_usages(cls, ctx: "RunContext", session_id: Optional[str], since: float) -> List[Dict[str, Any]]:
        """``last_token_usage`` of each model call of thread ``session_id`` at or after ``since`` (epoch
        seconds: the run's start, as a resumed thread's rollout holds earlier runs too), oldest first,
        from the rollout Codex keeps in its CODEX_HOME; [] when there is none."""
        if not session_id:
            return []
        found = []
        try:
            pattern = f"rollout-*-{glob.escape(session_id)}.jsonl"
            for path in sorted((cls.codex_home(ctx) / "sessions").rglob(pattern)):
                with path.open(encoding="utf-8", errors="replace") as lines:
                    for line in lines:
                        if '"token_count"' not in line:
                            continue
                        try:
                            event = json.loads(line)
                            at = datetime.fromisoformat(event["timestamp"].replace("Z", "+00:00")).timestamp()
                            usage = event["payload"]["info"]["last_token_usage"]
                            v = usage["input_tokens"]
                        except (ValueError, KeyError, TypeError, AttributeError):
                            continue
                        if at >= since and isinstance(v, int) and not isinstance(v, bool):
                            found.append(usage)
        except OSError:
            return []
        return found

    @classmethod
    def last_ctx_tokens(cls, ctx: "RunContext", session_id: Optional[str], since: float) -> Optional[int]:
        """The input tokens (cached included) of the run's latest model call; None when there is none."""
        calls = cls._call_usages(ctx, session_id, since)
        return calls[-1]["input_tokens"] if calls else None

    @classmethod
    def first_call(cls, ctx: "RunContext", session_id: Optional[str], since: float) -> Dict[str, int]:
        """``first_call_in`` (uncached input) and ``first_call_cr`` (cache read) of the run's first model
        call; {} when it is not recorded."""
        calls = cls._call_usages(ctx, session_id, since)
        cached = calls[0].get("cached_input_tokens") if calls else None
        if not isinstance(cached, int) or isinstance(cached, bool):
            return {}
        return {"first_call_in": max(calls[0]["input_tokens"] - cached, 0), "first_call_cr": cached}

    @classmethod
    def write_home(cls, ctx: "RunContext") -> Path:
        """Create the run dir and its CODEX_HOME holding the generated rules, and no login."""
        home = cls.codex_home(ctx)
        (home / "rules").mkdir(parents=True, exist_ok=True)
        rules = home / "rules" / CODEX_RULES_FILE
        text = codex_rules()
        if not rules.exists() or rules.read_text(encoding="utf-8") != text:
            tmp = rules.with_name(f".{CODEX_RULES_FILE}.{os.getpid()}.tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(tmp, rules)
        return home

    @classmethod
    def prepare_env(cls, ctx: "RunContext", env: Dict[str, str],
                    auth: Optional[Path] = None) -> Dict[str, str]:
        """Create the run dir and its CODEX_HOME (rules file, ``auth.json`` symlink) and point
        ``CODEX_HOME`` at it. ``TMPPREFIX`` moves zsh's here-document files into the run dir: the sandbox
        does not let a run write /tmp."""
        home = cls.write_home(ctx)
        if auth is None:
            user_home = env.get("CODEX_HOME") or os.environ.get("CODEX_HOME")
            auth = Path(user_home or Path.home() / ".codex") / "auth.json"
        link = home / "auth.json"
        if Path(auth).resolve() != link.resolve() and not link.is_symlink() and not link.exists():
            link.symlink_to(Path(auth).expanduser().resolve())
        return {**env, "CODEX_HOME": str(home), "TMPPREFIX": str(cls.run_dir(ctx) / "zsh")}

    @staticmethod
    def hook_args(hook: Dict[str, Any]) -> List[str]:
        """The Claude-shaped hook settings (``ClaudeRuntime.stop_hook``) as inline ``-c`` overrides."""
        out: List[str] = []
        for event, value in (hook.get("hooks") or {}).items():
            out += ["-c", f"hooks.{event}={_toml(value)}"]
        return ["--dangerously-bypass-hook-trust", *out] if out else []

    @staticmethod
    def task_prompt(ctx: "RunContext", prompt: str) -> str:
        """Give shell users the checkout path when starting in scratch."""
        if ctx.policy is not None and not ctx.policy.general_shell:
            return prompt
        return (f"The repository is at {ctx.cwd} (an absolute path): read it there. Your shell starts in "
                f"a scratch directory, so use absolute paths for repository files.\n\n{prompt}")

    def build_command(self, ctx: "RunContext", *, prompt: str, system: str, tools: str = "",
                      allowed: Optional[List[str]] = None, hook: Optional[Dict[str, Any]] = None,
                      model: Optional[str] = None, bin: Optional[str] = None,
                      max_budget_usd: Optional[float] = None) -> List[str]:
        """``tools``/``allowed`` have no Codex counterpart (sandbox and rules instead) and
        ``max_budget_usd`` none either (no in-turn cap: the run's cost is estimated after it finishes); they
        are accepted for the role builders' sake."""
        exe = bin if bin and Path(bin).name.startswith("codex") else self.default_bin
        policy = ctx.policy
        if policy is None:
            raise ValueError("a Codex run needs its sandbox policy")
        launch_cfg = codex_launch(policy)
        common = ["--json", "--skip-git-repo-check", "--ignore-user-config",
                  "-c", "approval_policy=never", "-c", "web_search=disabled"]
        if not launch_cfg["shell_tool"]:
            common += ["-c", "features.shell_tool=false", "-c", "features.unified_exec=false"]
        if not launch_cfg["shell_tool"] or policy.isolation == "srt":
            # some models offer spawn_agent despite the features; a sub-agent's sandbox is unverified
            common += ["-c", "features.multi_agent=false", "-c", "features.multi_agent_v2=false",
                       "-c", "agents.enabled=false"]
        if launch_cfg["mcp_grant"] is not None:
            # Codex asks approval for a writing MCP tool, which approval_policy=never refuses
            # outside danger-full-access. The server offers only what the snapshot names.
            launch = scoped_server(ctx, policy, launch_cfg["mcp_grant"])
            server = {"command": launch["command"], "required": True, "default_tools_approval_mode": "approve",
                      "args": launch["args"], "env_vars": list(SCOPED_ENV)}
            if policy.isolation == "srt":
                server["env_vars"].append("BLAST_PYLIB")
            common += ["-c", f"mcp_servers.blast={_toml(server)}"]
            system += scoped_note(policy)
        mode = launch_cfg["sandbox"]
        if ctx.resume:
            cmd = [exe, "exec", "resume", *common, "-c", f"sandbox_mode={mode}"]
        else:
            cmd = [exe, "exec", *common, "-s", mode, "-C", str(self.run_dir(ctx))]
        roots = [str((Path(ctx.home).resolve() / p).resolve()) for p in launch_cfg["writable_roots"]]
        # /tmp and $TMPDIR are writable roots by default; a run writes only the run dir and these (t69.21)
        if policy.isolation == "srt" and policy.general_shell:
            system += _SRT_SCRIPT_NOTE
        cmd += ["-c", "sandbox_workspace_write.writable_roots=" + json.dumps(roots),
                "-c", "sandbox_workspace_write.exclude_slash_tmp=true",
                "-c", "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                "-c", f"developer_instructions={_toml(system)}",
                *self.hook_args(hook or {})]
        if ctx.effort:
            cmd += ["-c", f"model_reasoning_effort={_toml(ctx.effort)}"]
        m = self.model_arg(model)
        if m:
            cmd += ["-m", m]
        if ctx.resume:
            cmd.append(ctx.session_id)
        cmd.append(self.task_prompt(ctx, prompt))
        return cmd

    @staticmethod
    def prompt_of(cmd: List[str]) -> Optional[str]:
        """The prompt of a built command: its last argument."""
        return cmd[-1] if len(cmd) > 2 and cmd[1] == "exec" else None

    @staticmethod
    def streaming(cmd: List[str]) -> Optional[List[str]]:
        return list(cmd) if "--json" in cmd else None  # always a stream

    @staticmethod
    def decoder(streaming: bool = False, requires_mcp: bool = False) -> "EventDecoder":
        return CodexDecoder()

    @staticmethod
    def parse_result(stdout: Optional[str], stderr: Optional[str], returncode: Optional[int]) -> Dict[str, Any]:
        return CodexDecoder().decode(stdout, stderr, returncode)


class CodexDecoder(EventDecoder):
    """``codex exec --json``: the last ``agent_message`` is ``result``, ``thread_id`` is
    ``session_id``, the last ``turn.completed`` usage (the thread's cumulative tokens) is ``usage``
    in Claude's key names. ``turn.failed``, an ``error`` event, a nonzero exit or no
    ``turn.completed`` make it ``is_error``; a nonzero exit with no events and a resume error on
    stderr is ``resume_failed``. No cost: Codex reports tokens only (the runner estimates one,
    ``estimate_cost``)."""

    def __init__(self) -> None:
        super().__init__()
        self.sid: Optional[str] = None
        self.message: Optional[str] = None
        self.error: Optional[str] = None
        self.usage: Optional[Dict[str, Any]] = None
        self.completed = self.failed = 0

    def event(self, ev: Dict[str, Any]) -> None:
        kind = ev.get("type")
        if kind == "thread.started" and ev.get("thread_id"):
            self.sid = str(ev["thread_id"])
        elif kind == "item.completed":
            item = ev.get("item") or {}
            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                self.message = item["text"]
        elif kind == "turn.completed":
            self.completed += 1
            if isinstance(ev.get("usage"), dict):
                self.usage = ev["usage"]
        elif kind == "turn.failed":
            self.failed += 1
            err = ev.get("error")
            self.error = (err.get("message") if isinstance(err, dict) else None) or self.error
        elif kind == "error":
            self.failed += 1
            self.error = self.error or ev.get("message")

    def observed(self) -> Dict[str, Any]:
        res: Dict[str, Any] = {}
        if self.sid:
            res["session_id"] = self.sid
        if self.usage is not None:
            u = {k: self.usage.get(k) for k in ("input_tokens", "cached_input_tokens", "output_tokens")}
            if all(isinstance(v, int) and not isinstance(v, bool) for v in u.values()):
                res["usage"] = {"input_tokens": max(0, u["input_tokens"] - u["cached_input_tokens"]),
                                "cache_read_input_tokens": u["cached_input_tokens"],
                                "output_tokens": u["output_tokens"]}
        return res

    def result(self, stdout: Optional[str], stderr: Optional[str], returncode: Optional[int]) -> Dict[str, Any]:
        res = self.observed()
        err_text = (stderr or "").strip()
        if not self.events and returncode not in (0, None) and (
                self.resume_named or "resume" in err_text.lower()):
            return {**res, "is_error": True, "subtype": "resume_failed", "result": err_text[-2000:]}
        if self.failed:
            subtype = "turn_failed"
        elif returncode != 0:
            subtype = f"exit_{returncode}"
        elif not self.completed:
            subtype = "no_result"
        else:
            subtype = "success"
        res.update(is_error=subtype != "success", subtype=subtype)
        if subtype == "success":
            res["result"] = self.message or ""
        else:
            res["result"] = self.error or self.message or (err_text or stdout or "")[-2000:]
        return res


# -- Copilot ----------------------------------------------------------------------------------

COPILOT_MODEL = "copilot"  # the alias: Copilot CLI's default model (``copilot:<model>`` names one)
# Read-only tool surface: the model sees only these tools (no edit/create), and writes are denied outright.
# A run without a general shell has none of these, only the scoped MCP tools (``blast-<name>``).
COPILOT_TOOLS = ("bash", "view", "grep", "glob")
COPILOT_ALLOWED = ("view", "read", "grep", "glob")  # the shell's board and code commands come from the policy
# Deny rules beat every allow: a guardrail against mutating commands, on top of the tool list.
COPILOT_DENIED = ("write", "shell(git commit)", "shell(git push)", "shell(git add)", "shell(rm)")


class CopilotRuntime:
    """``copilot -p --output-format json``: JSONL events on stdout, read-only.

    The run starts in the repository (``ctx.cwd``) and every write is denied, so it suits the roles
    that never change files (reviewer). A run without a general shell reads the repository and reaches
    the board through the scoped MCP tools only (tools_mcp.py, added with ``--additional-mcp-config``);
    one with a shell gets ``view``, ``grep``, ``glob`` and ``bash`` for read-only commands plus
    ``blast bb`` / ``blast mem query`` / ``blast code``. The CLI has no
    system-prompt flag, so the system prompt leads the prompt, and no Stop hook can be passed per run, so
    ``hook`` is ignored. It reports premium requests, not tokens or dollars: a run carries no usage or cost."""
    name = "copilot"
    default_bin = "copilot"
    cumulative_usage = False
    wraps_capture = transcript_progress = recovers_usage = False
    estimates_cost = False
    supports_srt = _declared_srt("copilot")
    reads_claude_lists = False
    view = staticmethod(lambda role, policy, plugin: copilot_view(role, policy, plugin))

    @staticmethod
    def author(author: str) -> str:
        """``claude-reviewer`` -> ``copilot-reviewer``."""
        return "copilot-" + author[len("claude-"):] if author.startswith("claude-") else author

    @staticmethod
    def spawn_cwd(ctx: "RunContext") -> str:
        return ctx.cwd

    @staticmethod
    def prepare_env(ctx: "RunContext", env: Dict[str, str]) -> Dict[str, str]:
        return env

    @staticmethod
    def model_arg(model: Optional[str]) -> Optional[str]:
        """The ``--model`` of ``model``: none for the bare ``copilot`` alias, ``M`` for ``copilot:M``."""
        _, _, m = (model or "").partition(":")
        return m or None

    @staticmethod
    def prompt_of(cmd: List[str]) -> Optional[str]:
        for i, arg in enumerate(cmd[:-1]):
            if arg in ("-p", "--prompt"):
                return cmd[i + 1]
        return None

    @staticmethod
    def shell_rules(policy: Optional["PermissionSnapshot"]) -> List[str]:
        """The shell commands of a run with a general shell. ``code`` stays for such a role."""
        if policy is None:
            raise ValueError("a Copilot run needs its sandbox policy")
        rules = [f"shell(blast bb {op}:*)" for op in policy.board_ops]
        rules += [f"shell(blast mem {op}:*)" for op in policy.memory_ops]
        if policy.code_tool or policy.general_shell:
            rules.append("shell(blast code:*)")
        return rules

    def build_command(self, ctx: "RunContext", *, prompt: str, system: str, tools: str = "",
                      allowed: Optional[List[str]] = None, hook: Optional[Dict[str, Any]] = None,
                      model: Optional[str] = None, bin: Optional[str] = None,
                      max_budget_usd: Optional[float] = None) -> List[str]:
        """``tools``/``allowed``/``hook``/``max_budget_usd`` have no Copilot counterpart (``COPILOT_*``
        and ``ctx.policy`` fix the tool surface); they are accepted for the role builders' sake."""
        exe = bin if bin and Path(bin).name.startswith("copilot") else self.default_bin
        policy = ctx.policy
        if policy is None:
            raise ValueError("a Copilot run needs its sandbox policy")
        extra: List[str] = []
        if policy.tool_surface == "mcp":
            names = scoped_tools(scoped_grant(policy))
            server = {"type": "local", **scoped_server(ctx, policy), "tools": ["*"]}
            extra = ["--additional-mcp-config", json.dumps({"mcpServers": {"blast": server}})]
            # Not Copilot's own view/grep/glob: no path check confines those to the repository.
            available = [f"blast-{n}" for n in names]
            allowed_rules = [f"blast({n})" for n in names]
            system += scoped_note(policy)
        else:
            available = list(COPILOT_TOOLS)
            allowed_rules = [*COPILOT_ALLOWED, *self.shell_rules(policy)]
        cmd = [exe, "-p", f"{system}\n\n{prompt}", "--output-format", "json", "--no-ask-user",
               "--no-custom-instructions", "--disable-builtin-mcps", "--no-auto-update", *extra,
               "--available-tools", *available]
        for rule in allowed_rules:
            cmd.append(f"--allow-tool={rule}")
        for rule in COPILOT_DENIED:
            cmd.append(f"--deny-tool={rule}")
        cmd.append(f"--resume={ctx.session_id}" if ctx.resume else f"--session-id={ctx.session_id}")
        m = self.model_arg(model)
        if m:
            cmd += ["--model", m]
        return cmd

    @staticmethod
    def streaming(cmd: List[str]) -> Optional[List[str]]:
        return None  # no native adapter

    @staticmethod
    def decoder(streaming: bool = False, requires_mcp: bool = False) -> "EventDecoder":
        return CopilotDecoder(requires_mcp=requires_mcp)

    @staticmethod
    def parse_result(stdout: Optional[str], stderr: Optional[str], returncode: Optional[int],
                     requires_mcp: bool = False) -> Dict[str, Any]:
        return CopilotDecoder(requires_mcp=requires_mcp).decode(stdout, stderr, returncode)


MCP_POLICY_BLOCKED_TEXT = (
    "组织策略禁用了第三方 MCP，Copilot 角色无法访问看板。请把该角色换成 Claude 或 Codex，"
    "例如 `blast set --project --model reviewer=opus`（可用真实角色名）。")


class CopilotDecoder(EventDecoder):
    """``copilot -p --output-format json``: the last non-empty ``assistant.message`` is ``result``,
    the final ``result`` event's ``sessionId`` is ``session_id`` and its ``exitCode`` (or the
    process's) decides ``is_error``.

    ``requires_mcp`` (a run with ``tool_surface == "mcp"``): an organisation policy that disables
    third-party MCP shows as a structured event (a ``policy`` warning, ``blast`` ``not_configured``, or a
    loaded-servers list without ``blast``); the run then ends ``mcp_policy_blocked``."""

    def __init__(self, requires_mcp: bool = False) -> None:
        super().__init__()
        self.requires_mcp = requires_mcp
        self.mcp_blocked = False
        self.sid: Optional[str] = None
        self.message: Optional[str] = None
        self.code: Optional[int] = None
        self.seen_result = False

    def event(self, ev: Dict[str, Any]) -> None:
        kind, data = ev.get("type"), ev.get("data") or {}
        if kind == "session.start" and data.get("sessionId"):
            self.sid = str(data["sessionId"])
        elif kind == "assistant.message" and isinstance(data.get("content"), str) and data["content"]:
            self.message = data["content"]
        elif self.requires_mcp and kind == "session.warning" and data.get("warningType") == "policy":
            self.mcp_blocked = True
        elif self.requires_mcp and kind == "session.mcp_server_status_changed":
            if data.get("serverName") == "blast" and data.get("status") == "not_configured":
                self.mcp_blocked = True
        elif self.requires_mcp and kind == "session.mcp_servers_loaded":
            servers = data.get("servers")
            if isinstance(servers, list) and not any(
                    x == "blast" or (isinstance(x, dict) and "blast" in (x.get("name"), x.get("serverName")))
                    for x in servers):
                self.mcp_blocked = True
        elif kind == "result":
            self.seen_result = True
            self.sid = str(ev.get("sessionId") or self.sid or "") or None
            if isinstance(ev.get("exitCode"), int):
                self.code = ev["exitCode"]

    def observed(self) -> Dict[str, Any]:
        return {"session_id": self.sid} if self.sid else {}

    def result(self, stdout: Optional[str], stderr: Optional[str], returncode: Optional[int]) -> Dict[str, Any]:
        err_text = (stderr or "").strip()
        res = self.observed()
        if self.mcp_blocked:
            return {**res, "is_error": True, "subtype": "mcp_policy_blocked", "result": MCP_POLICY_BLOCKED_TEXT}
        if not self.seen_result and returncode not in (0, None) and (
                self.resume_named or "resume" in err_text.lower()):
            return {**res, "is_error": True, "subtype": "resume_failed", "result": err_text[-2000:]}
        if returncode not in (0, None):
            subtype = f"exit_{returncode}"
        elif self.code not in (0, None):
            subtype = f"exit_{self.code}"
        elif not self.seen_result:
            subtype = "no_result"
        else:
            subtype = "success"
        res.update(is_error=subtype != "success", subtype=subtype)
        res["result"] = (self.message or "") if subtype == "success" else (
            self.message or err_text or (stdout or "")[-2000:])
        return res


COPILOT = CopilotRuntime()


CODEX = CodexRuntime()
Runtime = Union[ClaudeRuntime, CodexRuntime, CopilotRuntime]


def is_codex(model: Optional[str]) -> bool:
    return runtime_name_for(model) == CODEX_MODEL


def is_copilot(model: Optional[str]) -> bool:
    return runtime_name_for(model) == COPILOT_MODEL


# The runtime a launch without one is wrapped for; ``isolation.prepare`` always records its own.
ISOLATED_DEFAULT = CODEX


def runtime_for(model: Optional[str]) -> Runtime:
    """The runtime that runs ``model``: Codex for ``codex`` and ``codex-srt`` (each ``:<model>`` too), Copilot for ``copilot``
    and ``copilot:<model>``; Claude for its aliases, for any other model id, and when no model is named
    (Claude Code's own default)."""
    return ADAPTERS[runtime_name_for(model)]


class ExternalSession:
    """A person's claimed session: it has no command to build, only the snapshot it records."""
    name = "external"
    supports_srt = _declared_srt("external")
    reads_claude_lists = False
    view = staticmethod(lambda role, policy, plugin: external_view(role, policy, plugin))


ADAPTERS: Dict[str, Any] = {a.name: a for a in (CLAUDE, CODEX, COPILOT, ExternalSession())}


def view_for(name: str) -> Any:
    """The adapter called ``name`` (``claude``, ``codex``, ``copilot`` or ``external``): it maps a snapshot
    to the one its run records (``.view``) and says whether it can run under SRT (``.supports_srt``)."""
    if name not in ADAPTERS:
        raise ValueError(f"unknown runtime {name!r}")
    return ADAPTERS[name]


__all__ = ["CLAUDE", "CLAUDE_MODELS", "CODEX", "CODEX_MODEL", "CODEX_RATES", "CODEX_SRT_MODEL", "COPILOT", "COPILOT_MODEL",
           "ClaudeRuntime", "CodexRuntime", "CopilotRuntime", "ISOLATION", "RATE_FIELDS", "Runtime",
           "codex_cost", "codex_name", "codex_rates",
           "codex_rules", "claude_launch", "codex_launch", "claude_tool_lists", "claude_skill_lists", "view_for", "is_codex", "is_codex_srt", "is_copilot", "runtime_for"]
