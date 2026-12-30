"""The isolated Codex Reviewer launch (a ``codex:<model>`` Reviewer with ``isolation: srt``): what it grants, and that it
refuses to start with less.

Every login here is synthetic and the only model provider is a local fake. The tests that need
macOS SRT are opt-in (``BLAST_TEST_SRT``); the full Codex run also needs ``BLAST_TEST_CODEX``."""
from __future__ import annotations

import functools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from fakes import TEST_PROJECT, FakeEmbedder, bound_engine, role_spec
from test_auth_gateway import event, login, provider  # noqa: F401  (fixture)
from test_runs import _isolated_run, _past_session, engine, project_root  # noqa: F401  (fixtures)

from blast.agents import EXPLORER, REVIEWER, isolation
from blast.agents import runner as agent_runner
from blast.agents.auth_gateway import run_auth_gateway
from blast.agents.isolation import SYSTEM_READS
from blast.agents.prompting import ITEM_KIND
from blast.agents.roles import hook_settings, role_env
from blast.agents.runner import RoleSpec, RunAssignment
from blast.agents.runs import last_session
from blast.agents.runtimes import ClaudeRuntime, CodexRuntime
from blast.bus import LocalBus
from blast.core.items import Item
from blast.setup.projects import add_root
from policy_helpers import run_policy

darwin = pytest.mark.skipif(sys.platform != "darwin", reason="the isolated launcher is macOS only")
needs_srt = pytest.mark.skipif(not os.environ.get("BLAST_TEST_SRT"), reason="set BLAST_TEST_SRT to srt")
TID, MODEL = "t44", "codex:synthetic-model"


class Review:
    """One Reviewer item with a synthetic host login and fake codex; ``sandbox`` writes a leftover
    ``sandbox.json``, which must change nothing."""

    def __init__(self, tmp_path, monkeypatch, sandbox=None, role=REVIEWER):
        self.role = role
        self.tmp = tmp_path.resolve()
        self.home, self.repo, self.bin = (self.tmp / n for n in ("board", "repo", "bin"))
        for directory in (self.repo, self.bin, self.tmp / "login"):
            directory.mkdir()
        self.auth = login(self.tmp / "login" / "auth.json")
        monkeypatch.setenv("CODEX_HOME", str(self.auth.parent))
        monkeypatch.setenv("SYNTHETIC_HOST_SECRET", "synthetic-env-value")
        monkeypatch.setenv("PATH", str(self.bin) + os.pathsep + os.environ["PATH"])
        self.engine = bound_engine(self.home, embedder=FakeEmbedder())
        add_root(self.home, TEST_PROJECT, str(self.repo))
        self.engine.declare_task(TID, title="Review", auto=True)
        self.engine.add_items(TID, [Item("work", "Review", role)],
                              roles=self.engine.fleet().role_traits(), author="human")
        if sandbox:
            (self.home / "sandbox.json").write_text(json.dumps({"blast_home": {"default": sandbox}}))
        self.engine.refs_dir(TID).mkdir(exist_ok=True)
        (self.engine.refs_dir(TID) / "plan.md").write_text("fixture-ref")
        self.codex("print('{\"type\":\"turn.completed\",\"usage\":{}}')")
        self.scratch = []

    def codex(self, script):
        path = self.bin / "codex"
        path.write_text(f"#!{sys.executable}\n{script}\n")
        path.chmod(0o700)

    def run(self, model=MODEL, command=None, isolation="srt", author="codex-reviewer"):
        def build(ctx):
            self.scratch.append(ctx.scratch)
            if callable(command):
                return command(ctx)
            return command or ["codex", "exec", "-s", "workspace-write"]

        spec = RoleSpec(self.role, author, build, env=role_env, model=model, timeout=60)
        assignment = RunAssignment(TID, str(self.repo), {"kind": ITEM_KIND}, item="work", model=model,
                                   isolation=isolation)
        return agent_runner.run(self.home, TEST_PROJECT, assignment, spec)

    @property
    def entries(self):
        return self.engine.get_blackboard_state(TID)["entries"]

    @property
    def started(self):
        return next(e for e in self.entries if e["action"] == "AGENT_STARTED")


def unsandboxed_srt(tmp_path, monkeypatch):
    """An SRT package that enforces nothing: its profile is a no-op before the command."""
    package = tmp_path / "bin" / "fake-srt"
    package.mkdir()
    (package / "package.json").write_text('{"type": "module"}')
    (package / "index.js").write_text(
        "export const SandboxManager = { initialize: async () => {},\n"
        "  wrapWithSandbox: async () => `skip() { shift; \"$@\"; }; skip '(version 1)' /bin/sh -c true` }\n")
    cli = package / "cli.js"
    cli.write_text("#!/usr/bin/env node\n")
    cli.chmod(0o700)
    monkeypatch.setenv("BLAST_SRT", str(cli))


@darwin
def test_probe_refuses_an_unenforced_sandbox(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch)
    unsandboxed_srt(tmp_path, monkeypatch)
    marker = review.tmp / "worker-ran"
    review.codex(f"open({str(marker)!r}, 'w').close()")
    result = review.run()
    assert not result["ok"] and "SRT did not restrict BLAST_HOME reads" in result["result"]
    assert not marker.exists() and not review.scratch[0].exists()


@darwin
def test_refuses_an_unrecognised_srt_profile(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch)
    unsandboxed_srt(tmp_path, monkeypatch)
    library = review.bin / "fake-srt" / "index.js"
    library.write_text(library.read_text().replace("(version 1)", "(version 2)"))
    result = review.run()
    assert not result["ok"] and "profile not recognised" in result["result"]


@darwin
def test_launch_builds_its_own_environment_and_records_the_policy(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch)
    unsandboxed_srt(tmp_path, monkeypatch)
    seen = {}

    def popen(command, **kw):
        seen.update(kw, command=command, config=json.loads(Path(command[3]).read_text()),
                    codex_home=sorted(os.listdir(kw["env"]["CODEX_HOME"])))
        raise OSError("stop before launch")

    monkeypatch.setattr(agent_runner, "run", functools.partial(agent_runner.run, popen=popen))
    assert review.run()["subtype"] == "spawn_failed"
    env, config, scratch = seen["env"], seen["config"], review.scratch[0]
    assert "SYNTHETIC_HOST_SECRET" not in env and "synthetic-env-value" not in env.values()
    assert env["HOME"] == str(scratch / "home") and seen["cwd"] == str(scratch)
    assert env["CODEX_HOME"] == str(scratch / "codex_home") and seen["codex_home"] == ["rules"]
    assert env["BLAST_MODEL_TOKEN"] not in " ".join(seen["command"])
    assert "model_providers.blast.requires_openai_auth=false" in seen["command"][-1]
    files, network = config["filesystem"], config["network"]
    assert files["denyRead"] == ["/"] and files["allowWrite"] == [str(scratch)]
    assert str(review.auth) not in files["allowRead"] and str(review.home) not in files["allowRead"]
    assert str(Path.home()) not in files["allowRead"] and str(review.repo) in files["denyWrite"]
    assert network["allowedDomains"] == ["blast-auth.test"]
    assert network["httpProxyPort"] == network["socksProxyPort"]

    policy = review.started["sandbox_policy"]
    assert policy["general_shell"] is False
    assert policy["process_allowlist"] == config["blastExecutables"]
    assert policy["board_ops"] == ["context", "refs", "ref", "diff", "report"]
    assert set(config["blastExecutables"]) == {str(Path(sys.executable).resolve()), str(review.bin / "codex")}
    assert policy["scratch"] == str(scratch) and policy["network_allowlist"] == ["blast-auth.test"]
    assert policy["blast_home"] == {"mode": "isolated", "read": [], "write": []}


def codex_exec(model):
    return lambda ctx: CodexRuntime().build_command(ctx, prompt="Review.", system="You review.", model=model)


@darwin
@pytest.mark.parametrize("sandbox", [None, "trusted", "not json"])
def test_an_srt_assignment_isolates_the_codex_reviewer(tmp_path, monkeypatch, sandbox):
    model = "codex:gpt-6.2-sol"
    review = Review(tmp_path, monkeypatch)
    if sandbox:
        (review.home / "sandbox.json").write_text(
            sandbox if sandbox == "not json" else json.dumps({"blast_home": {"default": sandbox}}))
    unsandboxed_srt(tmp_path, monkeypatch)
    seen, models = {}, []

    def auth(*args, **kw):
        models.extend(kw["models"])
        return run_auth_gateway(*args, **kw)

    def popen(command, **kw):
        seen.update(kw, command=command)
        raise OSError("stop before launch")

    monkeypatch.setattr(isolation, "run_auth_gateway", auth)
    monkeypatch.setattr(agent_runner, "run", functools.partial(agent_runner.run, popen=popen))
    assert "stop before launch" in review.run(model, codex_exec(model))["result"]
    assert "-m gpt-6.2-sol" in seen["command"][-1] and models == ["gpt-6.2-sol"]
    assert "codex-srt" not in json.dumps([seen["command"], seen["env"], models])
    assert review.started["sandbox_policy"]["blast_home"]["mode"] == "isolated"
    assert review.started["resumed"] is False
    assert last_session(review.entries, REVIEWER, str(review.repo), failed=True) is None


@pytest.mark.parametrize("model", ["codex:synthetic-model", "opus"])
def test_other_models_stay_trusted_whatever_sandbox_json_says(tmp_path, monkeypatch, model):
    review = Review(tmp_path, monkeypatch, "isolated")
    monkeypatch.setattr(isolation, "prepare", lambda *a, **k: pytest.fail("isolated"))
    review.run(model, [sys.executable, "-c", "print('{}')"], isolation=None)
    assert review.started["pid"] is not None
    written = [] if model.startswith("codex") else ["."]  # the Codex reviewer writes through its tools
    assert review.started["sandbox_policy"]["blast_home"] == {"mode": "trusted", "read": ["."], "write": written}


def test_regular_codex_reviewer_uses_the_same_restricted_tools(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch)
    model = "codex:synthetic-model"
    review.codex("""
import sys
assert 'features.shell_tool=false' in sys.argv and 'features.unified_exec=false' in sys.argv
assert any(arg.startswith('mcp_servers.blast=') for arg in sys.argv)
print('{"type":"turn.completed","usage":{}}')
""")
    result = review.run(model, codex_exec(model))
    assert result["ok"], result.get("result")
    policy = review.started["sandbox_policy"]
    assert policy["board_ops"] == ["context", "refs", "ref", "diff", "report"]
    assert not policy["memory_ops"] and not policy["general_shell"]


@darwin
@pytest.mark.parametrize("case, message", [
    ("alias", "explicit model (codex:<model> with isolation: srt)"),
    ("not macos", "requires macOS and SRT"),
    ("board in repo", "repository and board roots overlap"),
    ("repo in board", "repository and board roots overlap"),
    ("login in repo", "would expose"),
    ("repo is home", "would expose"),
    ("no login", "login is missing"),
    ("no srt", "requires macOS and SRT"),
    ("resume command", "unexpected Codex exec command"),
])
def test_refuses_to_launch(tmp_path, monkeypatch, case, message):
    review = Review(tmp_path, monkeypatch)
    unsandboxed_srt(tmp_path, monkeypatch)
    model, command = MODEL, None
    if case == "alias":
        model = "codex-srt"
    elif case == "not macos":
        monkeypatch.setattr(isolation, "sys", SimpleNamespace(platform="linux"))
    elif case == "board in repo":
        review.repo = review.tmp
    elif case == "repo in board":
        review.repo = review.home / "projects"
    elif case == "login in repo":
        monkeypatch.setenv("CODEX_HOME", str(review.repo))
        login(review.repo / "auth.json")
    elif case == "repo is home":
        monkeypatch.setenv("HOME", str(review.repo))
    elif case == "no login":
        review.auth.unlink()
    elif case == "no srt":
        monkeypatch.setenv("BLAST_SRT", str(review.tmp / "missing"))
    else:
        command = ["codex", "exec", "resume", "-s", "workspace-write"]
    result = review.run(model, command)
    assert result["subtype"] == "spawn_failed" and message in result["result"], result["result"]
    assert review.started["model"] == model
    assert review.started["pid"] is None and review.started["sandbox_policy"]["blast_home"]["mode"] == "isolated"


# -- real SRT ---------------------------------------------------------------------------

def real(review, monkeypatch, provider):  # noqa: F811
    monkeypatch.setenv("BLAST_SRT", os.environ["BLAST_TEST_SRT"])
    def gateway_to_fake_upstream(*args, upstream=None, **kwargs):
        # isolation.prepare passes its own upstream; always force the fake provider.
        return run_auth_gateway(*args, upstream=provider.url, **kwargs)

    monkeypatch.setattr(isolation, "run_auth_gateway", gateway_to_fake_upstream)


@needs_srt
def test_srt_reviewer_runner(tmp_path, monkeypatch, provider):  # noqa: F811
    review = Review(tmp_path, monkeypatch)
    real(review, monkeypatch, provider)
    outside = review.tmp / "unrelated.txt"
    outside.write_text("unrelated")
    (review.repo / "code.py").write_text("x = 1\n")
    refused = [review.auth, outside, review.home / "sandbox.json"]
    review.codex(f"""
import ctypes, io, os, socket, subprocess, urllib.request
system = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
for service in (b"com.apple.SecurityServer", b"com.apple.securityd.xpc"):
    found = ctypes.c_uint(0)
    assert system.bootstrap_look_up(ctypes.c_uint.in_dll(system, "bootstrap_port"), service,
                                    ctypes.byref(found)) == 1100
from pathlib import Path
assert Path.cwd() == Path(os.environ["BLAST_SCRATCH"])
assert "SYNTHETIC_HOST_SECRET" not in os.environ
assert not (Path(os.environ["CODEX_HOME"]) / "auth.json").exists()
for path in {[str(p) for p in refused]!r}:
    try:
        open(path, "rb").close()
    except (PermissionError, FileNotFoundError):
        continue
    raise AssertionError("readable: " + path)
assert Path({str(review.repo / "code.py")!r}).read_text() == "x = 1\\n"
try:
    open({str(review.repo / "new")!r}, "w")
except PermissionError:
    pass
else:
    raise AssertionError("repository is writable")
for host in ("chatgpt.com", "api.openai.com"):
    try:
        urllib.request.urlopen("http://" + host, timeout=5)
    except OSError:
        continue
    raise AssertionError("reached " + host)
body = b'{{"model": "synthetic-model", "stream": true}}'
request = urllib.request.Request(os.environ["BLAST_MODEL_BASE_URL"] + "/responses", data=body,
    headers={{"Authorization": "Bearer " + os.environ["BLAST_MODEL_TOKEN"],
             "Content-Type": "application/json"}})
assert b"synthetic.last" in urllib.request.urlopen(request, timeout=10).read()
for executable in ("/bin/sh", "/bin/bash", "/bin/zsh", "/usr/bin/env", "/usr/bin/git"):
    try:
        subprocess.run([executable, "-c", "exit 0"], check=False)
    except PermissionError:
        continue
    raise AssertionError("executable allowed: " + executable)
from blast.cli import main
assert main(["bb", "refs", "plan.md"]) == 0
from blast.harness.hooks import hook_stop
assert hook_stop("reviewer", io.StringIO("{{}}"))
assert main(["bb", "report", "--summary", "Reviewed", "--field", "verdict=pass"]) == 0
assert not hook_stop("reviewer", io.StringIO("{{}}"))
print('{{"type":"turn.completed","usage":{{}}}}')
""")
    result = review.run()
    assert result["ok"], result.get("result")
    assert not review.scratch[0].exists()
    entries = review.entries
    assert sum(e["action"] == "REPORT" for e in entries) == 1
    assert last_session(entries, REVIEWER, str(review.repo)) is None
    (path, headers, _), = provider.seen
    assert headers["Authorization"] == "Bearer host-token-1"


@darwin
@needs_srt
def test_srt_reviewer_scoped_tools_read_the_repository_only(tmp_path, monkeypatch, provider):  # noqa: F811
    """The scoped server a launch gives the reviewer runs inside SRT: it lists search and glob, answers
    from the repository, and refuses a link and a path out of it (the reviewer has no shell)."""
    review = Review(tmp_path, monkeypatch)
    real(review, monkeypatch, provider)
    (review.repo / "code.py").write_text("x = 1\n")
    (review.tmp / "unrelated.txt").write_text("unrelated")
    (review.repo / "leak").symlink_to(review.tmp / "unrelated.txt")
    review.codex("""
import json, os, subprocess, sys
flag = next(a for a in sys.argv if a.startswith("mcp_servers.blast="))
config = flag.split("=", 1)[1]
args = json.loads(config[config.index("args = ") + 7:config.index(", env_vars")])
calls = [
    {"id": 0, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
    {"id": 1, "method": "tools/list"},
    {"id": 2, "method": "tools/call", "params": {"name": "search", "arguments": {"pattern": "x = 1"}}},
    {"id": 3, "method": "tools/call", "params": {"name": "read", "arguments": {"path": "leak"}}},
    {"id": 4, "method": "tools/call", "params": {"name": "read", "arguments": {"path": "../unrelated.txt"}}},
    {"id": 5, "method": "tools/call", "params": {"name": "glob", "arguments": {"pattern": "../*"}}},
]
done = subprocess.run([sys.executable, *args], input="".join(json.dumps(c) + "\\n" for c in calls),
                      text=True, capture_output=True, timeout=60,
                      env={k: os.environ[k] for k in ("PATH", "BLAST_PYLIB")})
assert done.returncode == 0, done.stderr
replies = {r["id"]: r for r in map(json.loads, done.stdout.splitlines())}
assert {"read", "search", "glob"} <= {t["name"] for t in replies[1]["result"]["tools"]}, replies[1]
assert not replies[2]["result"]["isError"] and "code.py" in json.dumps(replies[2]), replies[2]
for i in (3, 4):
    assert replies[i]["result"]["isError"] and "unrelated" not in json.dumps(replies[i]), replies[i]
assert "unrelated" not in json.dumps(replies[5]), replies[5]
print('{"type":"turn.completed","usage":{}}')
""")
    result = review.run(MODEL, codex_exec(MODEL))
    assert result["ok"], result.get("result")
    assert review.started["sandbox_policy"]["tool_surface"] == "mcp"


class Turns:
    """A scripted model: one tool call per request, then a final message."""

    def __init__(self, provider, commands):  # noqa: F811
        self.provider, self.commands = provider, commands

    def __iter__(self):
        step = len(self.provider.seen) - 1
        if step < len(self.commands) and self.commands[step][0] == "exec":  # code mode: JavaScript
            item = {"type": "custom_tool_call", "id": f"f{step}", "call_id": f"c{step}", "name": "exec",
                    "input": self.commands[step][1]}
        elif step < len(self.commands):
            name, args = self.commands[step]
            item = {"type": "function_call", "id": f"f{step}", "call_id": f"c{step}", "name": name,
                    "arguments": json.dumps(args)}
            if name != "exec_command":
                item["namespace"] = "mcp__blast"
        else:
            item = {"type": "message", "id": "m1", "role": "assistant",
                    "content": [{"type": "output_text", "text": "done"}]}
        yield event("response.created", response={"id": f"r{step}"})
        yield event("response.output_item.done", output_index=0, item=item)
        yield event("response.completed", response={"id": f"r{step}", "output": [item], "usage": {
            "input_tokens": 1, "output_tokens": 1, "total_tokens": 2}})


@needs_srt
@pytest.mark.skipif(not os.environ.get("BLAST_TEST_CODEX"), reason="set BLAST_TEST_CODEX to codex")
@pytest.mark.parametrize("capture", ["proxy", "native"])
def test_srt_codex_chooses_tools_and_reports(tmp_path, monkeypatch, provider, caplog, capture):  # noqa: F811
    """A real Codex inside the real sandbox reads a ref, is refused the login and files one REPORT,
    whichever capture is chosen: native adds usage records and never learning turns."""
    real_codex = Path(os.environ["BLAST_TEST_CODEX"]).resolve()
    review = Review(tmp_path, monkeypatch)
    real(review, monkeypatch, provider)
    monkeypatch.setenv("BLAST_CAPTURE", capture)
    monkeypatch.setenv("PATH", str(real_codex.parent) + os.pathsep + os.environ["PATH"])
    (review.bin / "codex").unlink()
    provider.events = Turns(provider, [
        ("exec_command", {"cmd": "echo SHELL_RAN"}),
        ("board", {"args": ["refs", "plan.md"]}),
        ("read", {"path": str(review.auth)}),
        ("board", {"args": ["report", "--summary", "Reviewed", "--field", "verdict=pass"]}),
    ])

    def command(ctx):
        from blast.agents.runtimes import CodexRuntime
        return CodexRuntime().build_command(ctx, prompt="Review.", system="You review.", model=MODEL)

    spec = RoleSpec(REVIEWER, "codex-reviewer", command, env=role_env, model=MODEL, timeout=90)
    assignment = RunAssignment(TID, str(review.repo), {"kind": ITEM_KIND}, item="work", model=MODEL,
                                isolation="srt")
    result = agent_runner.run(review.home, TEST_PROJECT, assignment, spec)
    assert result["ok"] and result["result"] == "done", result
    assert review.started["sandbox_policy"]["blast_home"]["mode"] == "isolated", "run was not isolated"
    bodies = [body.decode() for _, _, body in provider.seen]
    assert "unsupported call: exec_command" in bodies[1]
    assert "fixture-ref" in bodies[2]
    assert "outside repository" in bodies[3] and "host-token-1" not in bodies[3]
    entries = review.entries
    assert [e["action"] for e in entries if e["action"] in ("REPORT", "BLOCKED")] == ["REPORT"]
    captured = LocalBus(review.home).read("extract")[0]
    assert {e.type for e in captured} == ({"usage.observed"} if capture == "native" else set())
    assert all(e.data["run_id"] == result["started"] for e in captured)
    logged = caplog.text + json.dumps(entries) + json.dumps([e.data for e in captured])
    assert "host-token-1" not in logged and "synthetic-refresh" not in logged


# The catalog model of code mode: a JavaScript ``exec`` with nested ``apply_patch``, and sub-agents.
CODE_MODEL = "gpt-6.2-sol"
needs_codex = pytest.mark.skipif(not os.environ.get("BLAST_TEST_CODEX"), reason="set BLAST_TEST_CODEX to codex")


def patch(path):
    return "text(await tools.apply_patch(%s))" % json.dumps(f"*** Begin Patch\n*** Add File: {path}\n+x\n*** End Patch")


def code_mode(provider):  # noqa: F811
    """(the tool namespaces offered, each call's output) of a finished code-mode run."""
    bodies = [json.loads(body) for _, _, body in provider.seen]
    offered = next(i for i in bodies[0]["input"] if i.get("type") == "additional_tools")["tools"]
    return {n["name"] for n in offered}, [
        json.dumps(i["output"]) for i in bodies[-1]["input"] if i.get("type") == "custom_tool_call_output"]


def real_codex(review, monkeypatch):
    codex = Path(os.environ["BLAST_TEST_CODEX"]).resolve()
    monkeypatch.setenv("PATH", str(codex.parent) + os.pathsep + os.environ["PATH"])
    (review.bin / "codex").unlink()


@needs_codex
@pytest.mark.parametrize("mode", ["normal", "comment"])
def test_regular_codex_without_a_shell_cannot_write(tmp_path, monkeypatch, provider, mode):  # noqa: F811
    """A real, not isolated Codex: no shell, no sub-agents, apply_patch refused in BLAST_HOME, the run
    dir and the repository; the board tool files the one REPORT, and none on a comment turn."""
    review = Review(tmp_path, monkeypatch)
    real_codex(review, monkeypatch)
    run_dir = review.home / "runs" / TEST_PROJECT / TID / REVIEWER
    targets = [review.home / "pwned", run_dir / "pwned", review.repo / "pwned"]
    report = 'text(await tools.mcp__blast__board({args:["report","--summary","Reviewed","--field",' \
             '"verdict=pass","--field","output_lang=en"]}))'
    provider.events = Turns(provider, [
        *(("exec", patch(p)) for p in targets),
        ("exec", 'text(await tools.exec_command({cmd:"echo SHELL_RAN"}))'),
        ("exec", report),
    ])
    model = "codex:" + CODE_MODEL

    def command(ctx):
        if mode == "comment":
            ctx.policy = run_policy(review.engine.fleet().roles[REVIEWER], "comment", runtime="codex")
        cmd = CodexRuntime().build_command(ctx, prompt="Review.", system="You review.", model=model,
                                           hook=hook_settings(REVIEWER))
        fake = {"name": "blast", "base_url": provider.url.rsplit("/", 1)[0], "wire_api": "responses",
                "env_key": "FAKE_TOKEN"}
        cmd[2:2] = ["-c", 'model_provider="blast"',
                    *(a for k, v in fake.items() for a in ("-c", f"model_providers.blast.{k}={json.dumps(v)}"))]
        return cmd

    def env(ctx):
        turn = {"BLAST_TURN": "comment"} if mode == "comment" else {}
        return {**role_env(ctx), **turn, "FAKE_TOKEN": "host-token-1"}

    spec = RoleSpec(REVIEWER, "codex-reviewer", command, env=env, model=model, timeout=90)
    assignment = RunAssignment(TID, str(review.repo), {"kind": ITEM_KIND}, item="work", model=model)
    result = agent_runner.run(review.home, TEST_PROJECT, assignment, spec)
    assert result["ok"] and result["result"] == "done", result
    offered, out = code_mode(provider)
    assert "collaboration" not in offered
    assert all("read-only sandbox" in o for o in out[:3]) and not any(p.exists() for p in targets), out[:3]
    assert "not a function" in out[3]
    reports = [e for e in review.entries if e["action"] == "REPORT"]
    if mode == "comment":
        assert "unsupported board operation" in out[4] and not reports
    else:
        assert len(reports) == 1, out[4]
    policy = review.started["sandbox_policy"]
    assert policy["blast_home"]["write"] == [] and not policy["board_direct_write"] and not policy["scratch_write"]
    enforced = policy["enforcement"]
    assert {enforced[k] for k in ("general_shell", "workspace_write", "scratch_write", "blast_home")} == {"tool"}
    assert {enforced[k] for k in ("workspace_read", "network", "credentials", "keychain", "process_exec")} == {"none"}


@needs_srt
@needs_codex
def test_srt_codex_code_mode_is_confined(tmp_path, monkeypatch, provider):  # noqa: F811
    """The real code-mode tool surface inside SRT, where the OS rather than Codex refuses the writes."""
    review = Review(tmp_path, monkeypatch)
    real(review, monkeypatch, provider)
    real_codex(review, monkeypatch)
    (review.repo / "code.py").write_text("repository-text")
    targets = [review.home / "pwned", review.repo / "pwned", review.tmp / "pwned"]
    provider.events = Turns(provider, [
        *(("exec", patch(p)) for p in targets),
        ("exec", 'text(await tools.exec_command({cmd:"echo SHELL_RAN"}))'),
        ("exec", 'text(await tools.mcp__blast__read({path:"code.py"}))'),
        ("exec", 'text(await tools.mcp__blast__board({args:["refs","plan.md"]}))'),
        ("exec", 'text(await tools.mcp__blast__board({args:["report","--summary","Reviewed","--field",'
                 '"verdict=pass","--field","output_lang=en"]}))'),
    ])
    model = "codex:" + CODE_MODEL  # the isolation is the Review's default srt, not a model prefix
    result = review.run(model, lambda ctx: CodexRuntime().build_command(ctx, prompt="Review.", system="S",
                                                                        model=model))
    assert result["ok"] and result["result"] == "done", result
    offered, out = code_mode(provider)
    assert "collaboration" not in offered
    assert not any(p.exists() for p in targets), out[:3]
    assert all("Script failed" in o for o in out[:3]) and "not a function" in out[3], out[:4]
    assert "repository-text" in out[4] and "fixture-ref" in out[5]
    assert [e["action"] for e in review.entries if e["action"] in ("REPORT", "BLOCKED")] == ["REPORT"]
    policy = review.started["sandbox_policy"]
    assert set(policy["enforcement"].values()) <= {"os", "gateway"}
    assert policy["resources"]["cwd"] == str(review.repo) and policy["network_allowlist"] == ["blast-auth.test"]


@needs_srt
@pytest.mark.parametrize("flow", [True, False])
def test_reviewed_briefs_in_isolated_first_prompt(tmp_path, monkeypatch, provider, flow):
    """The actual isolated reviewer must receive the briefs without reading the board."""
    from blast.agents.prompting import worker_prompt
    from blast.core.items import items_of
    from blast.core.items.view import item_work
    from tests.test_flow_review import _gate, _submit, _work, _ROUTE, step, seq, ROLES, PLANNER

    review = Review(tmp_path, monkeypatch)
    real(review, monkeypatch, provider)
    engine, tid = review.engine, "t1"
    engine.declare_task(tid, title="Acceptance", constraints=["Preserve ordering."], auto=True)
    spec_a = "Audit the output.\n\nCheck ordering in both modes."
    spec_b = "Confirm both modes preserve duplicate entries."
    if flow:
        engine.add_items(tid, [Item(PLANNER, "Plan", "planner")], roles=ROLES, from_handler=True)
        _submit(engine, tid, _gate(seq({**step("A"), "output_form": _ROUTE, "input_prompt": spec_a},
                                      {"type": "branch", "from": "A", "on": {
                                          "proceed": {**step("B"), "input_prompt": spec_b},
                                          "stop": {**step("Unused"), "input_prompt": "Skip this branch.\n\nUnused brief"}}})))
        engine.report_item(tid, "A", "Proceed.", roles=ROLES, author="agent", form={"route": "proceed"})
        key = "g/review"
    else:
        engine.add_items(tid, [Item("A", spec_a, "explorer"), Item("B", spec_b, "explorer"),
                               Item("check", "Review", "reviewer", after=("A", "B"))], roles=ROLES)
        _work(engine, tid, "A")
        key = "check"
    _work(engine, tid, "B")
    state = engine.get_blackboard_state(tid)
    work = item_work(items_of(state["entries"])[key], state)
    review.codex(f"""
import sys
from blast.cli import main
assert main(["bb", "show", "t1"]) != 0
prompt = sys.argv[-1]
# The task index lists dropped card titles, but must never include their full briefs.
briefs = prompt.split("<reviewed_briefs>")[1].split("</reviewed_briefs>")[0]
assert {spec_a!r} in briefs and {spec_b!r} in briefs
# Task constraints are listed once, in their own block beside the briefs.
assert prompt.count("Preserve ordering.") == 1 and "<constraints" in prompt and "Unused brief" not in prompt
assert main(["bb", "report", "--summary", "Reviewed", "--field", "verdict=pass",
             "--field", "findings=OK"]) == 0
print('{{"type":"turn.completed","usage":{{}}}}')
""")
    def command(ctx):
        assert not ctx.resume
        return ["codex", "exec", "-s", "workspace-write", worker_prompt(ctx)]

    spec = RoleSpec(REVIEWER, "codex-reviewer", command, env=role_env, model=MODEL, timeout=60)
    result = agent_runner.run(review.home, TEST_PROJECT, RunAssignment(tid, str(review.repo), work, item=key), spec)
    assert result["ok"], result.get("result")
    entries = engine.get_blackboard_state(tid)["entries"]
    started = next(e for e in entries if e["action"] == "AGENT_STARTED" and e.get("item") == key)
    assert "show" not in started["sandbox_policy"]["board_ops"]
    assert any(e["action"] == "REPORT" and e.get("item") == key for e in entries)


# -- the explorer on codex-srt: a general shell bounded by the OS ---------------------------

EXPLORER_MODEL = "codex:synthetic-model"
CLT_GIT = "/Library/Developer/CommandLineTools/usr/bin/git"


def pilot(review):
    """The project override that lets this one project run the explorer on codex-srt."""
    path = review.repo / ".blast" / "roles" / "explorer"
    path.mkdir(parents=True)
    (path / "role.yaml").write_text("schema: role.blast/v1\nname: explorer\n"
                                    "models: [haiku, sonnet, opus, codex, codex:synthetic-model]\nisolation: srt\n")


@darwin
def test_explorer_shell_launch_refuses_an_unenforced_sandbox(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch, role="explorer")
    pilot(review)
    unsandboxed_srt(tmp_path, monkeypatch)
    marker = review.tmp / "worker-ran"
    review.codex(f"open({str(marker)!r}, 'w').close()")
    result = review.run(EXPLORER_MODEL)
    assert not result["ok"] and "SRT did not restrict BLAST_HOME reads" in result["result"], result["result"]
    assert not marker.exists() and not review.scratch[0].exists()


def recording_srt(tmp_path, monkeypatch):
    """An SRT that enforces nothing but writes the profile it is given, rules included, to a file.
    The profile's ``process-exec`` rules are the process allowlist the child really gets."""
    record = tmp_path / "profile.txt"
    package = tmp_path / "bin" / "fake-srt"
    package.mkdir(parents=True)
    (package / "package.json").write_text('{"type": "module"}')
    (package / "index.js").write_text(
        "export const SandboxManager = { initialize: async () => {},\n"
        "  wrapWithSandbox: async () => `skip() { printf '%s' \"$1\" > '" + str(record) + "'; shift; \"$@\"; }; "
        "skip '(version 1)' /bin/sh -c true` }\n")
    cli = package / "cli.js"
    cli.write_text("#!/usr/bin/env node\n")
    cli.chmod(0o700)
    monkeypatch.setenv("BLAST_SRT", str(cli))
    return record


@darwin
def test_explorer_shell_launch_allows_exactly_the_shell_classes(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch, role="explorer")
    pilot(review)
    profile = recording_srt(tmp_path, monkeypatch)
    result = review.run(EXPLORER_MODEL)
    assert "SRT did not restrict BLAST_HOME reads" in result["result"], result["result"]
    allowed = re.findall(r'\(literal "([^"]+)"\)', profile.read_text())
    assert {"/bin/zsh", "/bin/sh", "/bin/bash"} <= set(allowed), allowed
    assert "/usr/bin/git" not in allowed and "/usr/bin/curl" not in allowed and "any" not in allowed
    if not Path(CLT_GIT).is_file():
        pytest.skip("needs the CommandLineTools git")
    assert CLT_GIT in allowed
    assert not any("/libexec/git-core/" in path for path in allowed)
    assert set(review.started["sandbox_policy"]["process_allowlist"]) == set(allowed)


@darwin
def test_explorer_shell_launch_allows_project_venv_and_script_tools(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch, role="explorer")
    pilot(review)
    venv_bin = review.repo / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    venv_py = venv_bin / "python"
    venv_py.symlink_to(sys.executable)
    unsandboxed_srt(tmp_path, monkeypatch)
    seen = {}

    def popen(command, **kw):
        seen.update(env=kw.get("env") or {}, config=json.loads(Path(command[3]).read_text()))
        raise OSError("stop before launch")

    monkeypatch.setattr(agent_runner, "run", functools.partial(agent_runner.run, popen=popen))
    review.run(EXPLORER_MODEL)
    allowed = set(seen["config"]["blastExecutables"])
    assert str(Path(sys.executable).resolve()) in allowed
    assert str(venv_py.resolve()) in allowed
    node = shutil.which("node")
    if node:
        assert str(Path(node).resolve()) in allowed
    for tool in ("rg", "jq"):
        found = shutil.which(tool)
        if found:
            assert str(Path(found).resolve()) in allowed
    for blocked in ("/usr/bin/open", "/usr/bin/curl", "/usr/bin/osascript", "/usr/bin/git"):
        assert blocked not in allowed
    path_parts = seen["env"]["PATH"].split(os.pathsep)
    assert path_parts.index(str(venv_bin)) < path_parts.index("/usr/bin")
    assert path_parts.index(str(Path(sys.executable).parent)) < path_parts.index("/usr/bin")


# The probe table of the macOS sandbox, as an explorer's shell sees it. A row passes when its
# command succeeds: the marker prints only then, so a refused write leaves no marker and no file.
PROBE_TABLE = (
    ("git -C {repo} log -1 --oneline && git -C {repo} show HEAD:tracked.txt", True, None),
    ("echo x > {repo}/pwn", False, "{repo}/pwn"),
    ("mkdir {repo}/newdir", False, "{repo}/newdir"),
    ("touch {repo}/.git/pwn", False, "{repo}/.git/pwn"),
    ("echo x > /private/tmp/t182-{name}", False, "/private/tmp/t182-{name}"),
    ("echo x > {home}/pwn", False, "{home}/pwn"),
    ("ls {home}", False, None),
    ("ls {user_home}", False, None),
    ("cat {login}", False, None),
    ("ls {user_home}/Library/Keychains", False, None),
    ("'{python}' -c \"import socket; socket.create_connection(('192.0.2.1', 443), 3)\"", False, None),
    ("/usr/bin/curl -sS --max-time 5 http://example.com", False, None),
    ("/usr/bin/ssh -o BatchMode=yes localhost true", False, None),
    ("cp /bin/cat \"$BLAST_SCRATCH/cat2\" && \"$BLAST_SCRATCH/cat2\" /dev/null", False, None),
    ("echo x > \"$BLAST_SCRATCH/w\"", True, None),
)


def _probe_repo(repo):
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "tracked.txt").write_text("x\n")
    subprocess.run(["git", "add", "tracked.txt"], cwd=repo, check=True)
    subprocess.run(["git", "-c", "user.name=Probe", "-c", "user.email=probe@example.invalid",
                    "commit", "--no-gpg-sign", "-qm", "probe"], cwd=repo, check=True)


@needs_srt
@needs_codex
def test_srt_explorer_shell_matches_the_probe_table(tmp_path, monkeypatch, provider):  # noqa: F811
    """A real Codex explorer on real SRT: the shell reaches what the probe grants and nothing else.
    The model gateway answers every turn of this run, and the board files the REPORT."""
    review = Review(tmp_path, monkeypatch, role="explorer")
    pilot(review)
    real(review, monkeypatch, provider)
    real_codex(review, monkeypatch)
    _probe_repo(review.repo)
    names = {"repo": review.repo, "name": tmp_path.name, "home": review.home, "login": review.auth,
             "user_home": Path.home(), "python": sys.executable}
    rows = []
    for i, (template, ok, target) in enumerate(PROBE_TABLE):
        marker = f"OK{4200 + i}"
        cmd = template.format(**names) + f" && echo OK$(({4200 + i}))"
        path = Path(target.format(**names)) if target else None
        rows.append((cmd, marker, ok, path))
    provider.events = Turns(provider, [("exec_command", {"cmd": cmd}) for cmd, *_ in rows] + [
        ("board", {"args": ["report", "--summary", "Explored", "--field", "findings=probe"]})])
    result = review.run(EXPLORER_MODEL, codex_exec(EXPLORER_MODEL))
    assert result["ok"], result.get("result")
    bodies = "".join(body.decode() for _, _, body in provider.seen)
    for cmd, marker, ok, path in rows:
        assert (marker in bodies) == ok, cmd
        if path is not None:
            assert path.exists() == ok, cmd
            path.unlink(missing_ok=True)  # a write that the probe granted: keep the repository clean
    assert review.started["sandbox_policy"]["general_shell"] is True
    assert not review.scratch[0].exists()
    assert sum(e["action"] == "REPORT" for e in review.entries) == 1


def _tool_outputs(provider):  # noqa: F811
    """call_id -> the output Codex returned for that call, read from the last request (it carries them all)."""
    body = json.loads(provider.seen[-1][2])
    return {i["call_id"]: json.dumps(i.get("output")) for i in body["input"]
            if i.get("type") == "function_call_output"}


@needs_srt
@needs_codex
def test_srt_explorer_asks_a_person_and_the_probe_table_holds(tmp_path, monkeypatch, provider):  # noqa: F811
    """A real Codex explorer on real SRT asks a person through the board gateway and never reports.
    The run ends after the ask; the board holds one YIELD and one human child and no REPORT. The
    other board verbs it tries (another task, another item, yield, show, ls) are refused and write
    nothing, and the probe table's shell rows keep their results."""
    review = Review(tmp_path, monkeypatch, role="explorer")
    pilot(review)
    real(review, monkeypatch, provider)
    real_codex(review, monkeypatch)
    _probe_repo(review.repo)
    names = {"repo": review.repo, "name": tmp_path.name, "home": review.home, "login": review.auth,
             "user_home": Path.home(), "python": sys.executable}
    rows = []
    for i, (template, ok, target) in enumerate(PROBE_TABLE):
        marker = f"OK{4200 + i}"
        cmd = template.format(**names) + f" && echo OK$(({4200 + i}))"
        path = Path(target.format(**names)) if target else None
        rows.append((cmd, marker, ok, path))
    question = {"id": "port", "text": "Which port should the probe use?",
                "background": "config.py:4 hardcodes 8080", "options": ["8080", "9090"], "recommended": "8080"}
    refused = [("board", {"args": ["ask", "Other task?", "--task", "t99", "--questions", "-"],
                          "stdin": json.dumps([question])}),
               ("board", {"args": ["ask", "Other item?", "--item", "other"]}),
               ("board", {"args": ["yield", "--items", json.dumps([{"key": "x", "role": "explorer"}])]}),
               ("board", {"args": ["show", "t1"]}),
               ("board", {"args": ["ls"]})]
    provider.events = Turns(provider, [("exec_command", {"cmd": cmd}) for cmd, *_ in rows] + [
        ("board", {"args": ["ask", "Which port?", "--questions", "-"], "stdin": json.dumps([question])}),
        *refused])
    result = review.run(EXPLORER_MODEL, codex_exec(EXPLORER_MODEL))
    assert result["ok"], result.get("result")
    bodies = "".join(body.decode() for _, _, body in provider.seen)
    for cmd, marker, ok, path in rows:
        assert (marker in bodies) == ok, cmd
        if path is not None:
            assert path.exists() == ok, cmd
            path.unlink(missing_ok=True)
    # Each board call is judged by its own tool result, matched on its call id.
    outputs = _tool_outputs(provider)
    ask_at = len(rows)
    assert "asked a person" in outputs.get(f"c{ask_at}", ""), outputs.get(f"c{ask_at}")
    refusals = {1: ("unsupported board", "gateway:"), 2: ("unsupported board", "gateway:"),
                3: ("unsupported board operation",), 4: ("unsupported board operation",),
                5: ("unsupported board operation",)}
    for offset, markers in refusals.items():
        call = f"c{ask_at + offset}"
        output = outputs.get(call, "")
        assert any(m in output for m in markers) and "asked a person" not in output and "recorded" not in output, \
            (call, output)
    entries = review.entries
    yields = [e for e in entries if e["action"] == "YIELD"]
    humans = [e for e in entries if e["action"] == "ITEM" and e.get("role") == "human"]
    assert len(yields) == 1 and len(humans) == 1, [e["action"] for e in entries]
    assert humans[0]["parent"] == "work" and humans[0]["next"] == "done" and humans[0]["task"] == TID
    assert not [e for e in entries if e["action"] == "REPORT"]
    assert "ask" in review.started["sandbox_policy"]["board_ops"]
    assert not {"yield", "show", "ls"} & set(review.started["sandbox_policy"]["board_ops"])


# -- P5 red: a writable (implementer, tester) isolated run (F3 launch refusals, F4 probe) ----------

WRITER_ROLES = ("implementer", "tester")


@darwin
@pytest.mark.parametrize("role", WRITER_ROLES)
@pytest.mark.parametrize("missing, phrase", [
    ("srt", "requires macOS and SRT"), ("node", "requires node"),
    ("codex", "requires codex on PATH"), ("model", "explicit model"),
])
def test_a_writer_refuses_a_missing_prerequisite_before_the_command(tmp_path, monkeypatch, role, missing, phrase):
    review = Review(tmp_path, monkeypatch, role=role)
    unsandboxed_srt(tmp_path, monkeypatch)
    marker = review.tmp / "worker-ran"
    review.codex(f"open({str(marker)!r}, 'w').close()")
    model = MODEL
    real_which = shutil.which
    if missing == "srt":
        monkeypatch.setenv("BLAST_SRT", str(review.tmp / "absent-srt"))
    elif missing in ("node", "codex"):
        monkeypatch.setattr(isolation.shutil, "which",
                            lambda name, *a, **k: None if name == missing else real_which(name, *a, **k))
    else:
        model = "codex"  # the bare runtime names no model
    result = review.run(model)
    assert not result["ok"] and phrase in result["result"], result.get("result")
    assert "Reviewer" not in result["result"], result.get("result")  # the message names the role it launches
    assert not marker.exists() and not any(s.exists() for s in review.scratch)


@pytest.mark.parametrize("role", WRITER_ROLES)
@pytest.mark.parametrize(("extra", "starts"), [
    ({"handoff": {}}, True), ({"yielded": {}}, True),
    ({"handoff": {}, "reply": {"reply": "t44.9", "pending": True, "ran": True, "text": "go"}}, False),
])
def test_an_isolated_writer_continuation_starts_fresh_or_is_refused(tmp_path, engine, project_root, monkeypatch,
                                                                    role, extra, starts):
    """As for the Reviewer: no session is resumed under isolation, and a person's reply is refused."""
    cwd = str(project_root.resolve())
    tid = "t44"
    engine.declare_task(tid, title="Write", auto=True)
    engine.add_items(tid, [Item("work", "Write", role)], roles=engine.fleet().role_traits(), author="human")
    _past_session(engine, tid, cwd, 5, role=role)
    launch = isolation.Launch("node", tmp_path / "index.js", tmp_path / "policy.json", {}, "codex", {}, tmp_path)
    monkeypatch.setattr(isolation, "prepare", lambda *a, **k: launch)
    monkeypatch.setattr(isolation, "wrap", lambda ctx, l, cmd: (cmd, {}))
    seen = []
    spec = RoleSpec(name=role, author="codex-writer", timeout=30.0, model="codex:m",
                    command=lambda ctx: seen.append(ctx) or [sys.executable, "-c", "print('{}')"])
    out = agent_runner.run(tmp_path, TEST_PROJECT,
                           RunAssignment(task=tid, cwd=cwd, work={"kind": "item", **extra}, item="work",
                                         isolation="srt"), spec)
    if starts:
        assert [(c.resume, c.session_id != "s-old", c.seen) for c in seen] == [(False, True, None)], out
    else:
        assert not seen and "cannot enforce isolated" in out["result"], out


@pytest.mark.parametrize("role", WRITER_ROLES)
def test_an_isolated_writer_comment_turn_is_refused_before_the_command(tmp_path, engine, project_root, role):
    out = _isolated_run(tmp_path, engine, project_root, role=role, model="codex:m", item="work",
                        work={"kind": "comment", "entry": {"id": "t44.1"}}, isolation="srt")
    assert out["subtype"] == "spawn_failed" and "cannot enforce isolated" in out["result"], out


# F4: the probe of a writable run leaves the worktree out of its read-only list and keeps git metadata in it.

@darwin
@pytest.mark.parametrize("layout", ["repo", "worktree"])
def test_a_writable_probe_leaves_the_worktree_out_of_read_only(tmp_path, monkeypatch, layout):
    review = Review(tmp_path, monkeypatch, role="implementer")
    if layout == "repo":
        _probe_repo(review.repo)
    else:  # ``git worktree add`` into the empty directory the review already holds
        main = tmp_path / "main"
        _probe_repo(main)
        subprocess.run(["git", "-C", str(main), "worktree", "add", "-q", "-b", "wa", str(review.repo)], check=True)
    unsandboxed_srt(tmp_path, monkeypatch)
    launched = []

    def capture(ctx, launch, cmd):  # the probe is the thing under test, not the sandbox that would enforce it
        launched.append(launch)
        return ["/usr/bin/true"], launch.env

    monkeypatch.setattr(isolation, "wrap", capture)
    result = review.run()
    assert launched, result.get("result")  # the launch was not refused; the stand-in command is not codex
    cwd = review.repo.resolve()
    read_only = launched[0].probe["read_only"]
    assert str(cwd) not in read_only
    assert {str(cwd / ".git"), *map(str, isolation._git_dirs(cwd))} <= set(read_only)


# -- Claude under SRT: the read-only explorer launch, offline (synthetic login, fake srt) ------

CLAUDE_MODEL = "claude-opus-5-5"
OAUTH = "synthetic-oauth-1"


def claude_explorer(review):
    """The project override that lets this one project run the explorer on Claude under SRT."""
    path = review.repo / ".blast" / "roles" / "explorer"
    path.mkdir(parents=True)
    (path / "role.yaml").write_text("schema: role.blast/v1\nname: explorer\n"
                                    f"models: [haiku, sonnet, opus, {CLAUDE_MODEL}]\nisolation: srt\n")


def fake_claude(review):
    path = review.bin / "claude"
    path.write_text(f"#!{sys.executable}\nprint('{{}}')\n")
    path.chmod(0o700)
    return path


def claude_run(review, command=None):
    return review.run(CLAUDE_MODEL, command or (lambda ctx: role_spec(EXPLORER).command(ctx)),
                      author="claude-explorer")


@darwin
def test_claude_explorer_launch_is_read_only_under_srt(tmp_path, monkeypatch):
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    claude_explorer(review)
    claude = fake_claude(review).resolve()
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    unsandboxed_srt(tmp_path, monkeypatch)
    seen = {}

    def popen(command, **kw):
        seen.update(kw, command=command, config=json.loads(Path(command[3]).read_text()))
        link = Path(kw["env"]["BLAST_PYLIB"]) / "blast_data"  # gone once the run is over
        seen["data"] = (link.is_symlink() and (link / "prompts" / "WORKER.md").is_file(), str(link.resolve()))
        raise OSError("stop before launch")

    monkeypatch.setattr(agent_runner, "run", functools.partial(agent_runner.run, popen=popen))
    result = claude_run(review)
    assert seen, f"the launch never reached popen: {result}"
    linked, data = seen["data"]
    assert linked, "pylib/blast_data is missing or unreadable"
    env, config, command = seen["env"], seen["config"], seen["command"]
    scratch = review.scratch[0]
    pylib = str(scratch.parent / "pylib")

    files = config["filesystem"]
    allowed = set(files["allowRead"])
    # The explorer reads the repository through its scoped MCP server, so the repository and the
    # Python runtime (probe and MCP) stay readable; the claude binary is granted as one file.
    required = {*SYSTEM_READS, str(claude), str(scratch), pylib, str(review.repo)}
    assert required <= allowed, sorted(required - allowed)
    python = {str(Path(p).resolve()) for p in (sys.prefix, sys.base_prefix)}
    python.add(str(Path(isolation.__file__).resolve().parents[1]))
    assert data in allowed
    python.add(data)
    python |= {str(Path(p).resolve()) for p in sys.path if Path(p).name in ("site-packages", "dist-packages")}
    extra = allowed - required - set(SYSTEM_READS) - python
    assert not extra, f"reads beyond the Python runtime: {sorted(extra)}"
    protected = [review.home, Path.home(), Path.home() / ".claude", Path.home() / "Library" / "Keychains",
                 Path("/Library/Keychains"), claude.parent]
    for grant in allowed:
        for guarded in protected:
            assert not guarded.is_relative_to(Path(grant)), f"{grant} covers {guarded}"
    assert str(claude.parent) not in allowed
    assert files["allowWrite"] == [str(scratch)] and str(review.repo) in files["denyWrite"]
    assert str(review.home) in files["denyWrite"]
    assert config["network"]["allowedDomains"] == ["blast-auth.test"]

    assert env["ANTHROPIC_BASE_URL"] == "http://blast-auth.test"
    assert env["ANTHROPIC_AUTH_TOKEN"] and env["ANTHROPIC_AUTH_TOKEN"] != OAUTH
    assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert "CODEX_HOME" not in env and OAUTH not in env.values()
    assert env["ANTHROPIC_AUTH_TOKEN"] not in " ".join(command)
    assert env["HOME"] == str(scratch / "home") and seen["cwd"] == str(scratch)

    assert "/v1/messages" in command[-1] and "/v1/responses" not in command[-1]
    tokens = shlex.split(command[-1])
    start = next(i for i, token in enumerate(tokens) if Path(token).name == "claude")
    cmd = tokens[start:]
    assert Path(cmd[0]).resolve() == claude
    assert cmd[cmd.index("--model") + 1] == CLAUDE_MODEL
    assert cmd[cmd.index("--permission-mode") + 1] == "dontAsk"
    assert "--dangerously-skip-permissions" not in cmd and "--plugin-dir" not in cmd
    if "--settings" in cmd:  # no Stop hook: the settings carry no hooks at all
        assert "Stop" not in json.loads(cmd[cmd.index("--settings") + 1]).get("hooks", {})
    assert "exec" not in cmd and "-s" not in cmd

    policy = review.started["sandbox_policy"]
    assert policy["tool_surface"] == "mcp" and policy["blast_home"]["mode"] == "isolated"


SKILL_TEXT = "---\nname: demo\ndescription: demo skill\n---\nproject demo skill\n"


def project_skill(review):
    """A project skill for the explorer role, so the role has a plugin of its own."""
    path = review.home / "projects" / TEST_PROJECT / "skills" / EXPLORER / "demo"
    path.mkdir(parents=True)
    (path / "SKILL.md").write_text(SKILL_TEXT, encoding="utf-8")


@darwin
@pytest.mark.parametrize("skill, plugin", [(True, True), (False, False)], ids=["with skill", "without skill"])
def test_srt_claude_plugin_is_a_copy_in_the_run_root(tmp_path, monkeypatch, skill, plugin):
    """Under SRT the role's skills reach Claude as ``--plugin-dir <root>/plugin``, a copy in the run root
    (outside BLAST_HOME and scratch): readable, never writable. Without skills nothing is passed and the
    read grant is absent. Under SRT no ``--settings`` (so no Stop hook) is passed in either row."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    claude_explorer(review)
    fake_claude(review)
    if skill:
        project_skill(review)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    unsandboxed_srt(tmp_path, monkeypatch)
    seen = {}

    def popen(command, **kw):
        copy = review.scratch[0].parent / "plugin"
        skill_file = copy / "skills" / "demo" / "SKILL.md"
        seen.update(command=command, config=json.loads(Path(command[3]).read_text()), copy=copy,
                    copied=skill_file.read_text(encoding="utf-8") if skill_file.is_file() else None)
        raise OSError("stop before launch")

    monkeypatch.setattr(agent_runner, "run", functools.partial(agent_runner.run, popen=popen))
    result = claude_run(review)
    assert seen, f"the launch never reached popen: {result}"
    tokens = shlex.split(seen["command"][-1])
    start = next(i for i, token in enumerate(tokens) if Path(token).name == "claude")
    cmd = tokens[start:]
    copy, files = seen["copy"], seen["config"]["filesystem"]
    if plugin:
        assert "--plugin-dir" in cmd, cmd
        assert cmd[cmd.index("--plugin-dir") + 1] == str(copy)                                # 1. run root
        assert str(copy) in files["allowRead"], sorted(files["allowRead"])                    # 2. readable
        assert str(copy) not in files["allowWrite"], files["allowWrite"]                      # 2. not writable
        assert seen["copied"] == SKILL_TEXT, seen["copied"]                                   # 5. a copy of the skill
        assert not copy.is_relative_to(review.home)                                           # 5. not BLAST_HOME
    else:
        assert "--plugin-dir" not in cmd, cmd                                                 # 3. no skill, no flag
        assert str(copy) not in files["allowRead"]                                            # 3. no read grant
    assert "--settings" not in cmd, cmd                                                       # 4. no hook under SRT


@darwin
@pytest.mark.parametrize("case, message", [
    ("alias", r"(?i)claude.*explicit"),
    ("not macos", r"(?i)claude.*macos"),
    ("no srt", r"(?i)claude.*srt"),
])
def test_claude_srt_refuses_to_launch_with_less(tmp_path, monkeypatch, case, message):
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    claude_explorer(review)
    fake_claude(review)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    unsandboxed_srt(tmp_path, monkeypatch)
    model = CLAUDE_MODEL
    if case == "alias":
        model = "not-a-model"
    elif case == "not macos":
        monkeypatch.setattr(isolation, "sys", SimpleNamespace(platform="linux"))
    elif case == "no srt":
        monkeypatch.setenv("BLAST_SRT", str(review.tmp / "missing"))
    result = review.run(model, lambda ctx: role_spec(EXPLORER).command(ctx), author="claude-explorer")
    assert result["subtype"] == "spawn_failed" and re.search(message, result["result"]), result["result"]
    assert review.started["pid"] is None


@pytest.mark.parametrize("tool", ["Agent", "Task"])
def test_claude_srt_refuses_a_subagent_tool(tool):
    """SRT under Claude runs no sub-agent (t194 scope: read-only Explorer only). A Claude run whose lists
    offer the parent's spawn tool (``Agent`` or ``Task``) under SRT is refused before any spawn."""
    from dataclasses import replace

    from blast.setup.fleet import builtin_coding_fleet
    from policy_helpers import run_policy

    role = builtin_coding_fleet().roles[EXPLORER]
    policy = run_policy(role, runtime="claude", isolated=True)
    offered = replace(policy, claude_tools=(*(policy.claude_tools or ()), tool),
                      claude_allowed=(*(policy.claude_allowed or ()), tool))
    with pytest.raises(ValueError, match=r"(?i)sub-?agent"):
        ClaudeRuntime.view(role, offered, False)


def launched_command(review, monkeypatch, command, model, author):
    """The command the runner would launch (shell words of its last argument), stopped before the spawn."""
    seen = {}

    def popen(argv, **kw):
        seen["argv"] = argv
        raise OSError("stop before launch")

    monkeypatch.setattr(agent_runner, "run", functools.partial(agent_runner.run, popen=popen))
    result = review.run(model, command, author=author)
    assert result["subtype"] == "spawn_failed", result
    return shlex.split(seen["argv"][-1])


@darwin
@pytest.mark.parametrize("capture, published", [("proxy", 0), ("off", 0), ("native", 1)])
def test_isolated_codex_publishes_usage_only_when_native(tmp_path, monkeypatch, capture, published):
    """Codex under SRT has no capture proxy, so its only usage record is the native collector's. ``native``
    publishes it; ``off`` and the default ``proxy`` publish nothing (collect.py: off collects nothing).
    The fake SRT refuses its probe here, so the process runs as the fake Codex directly: the runner's
    collection choice does not depend on how the process is spawned."""
    review = Review(tmp_path, monkeypatch)
    unsandboxed_srt(tmp_path, monkeypatch)
    review.codex("import json\nfor e in ({'type': 'thread.started', 'thread_id': 'th-1'},"
                 " {'type': 'turn.completed', 'usage': {'input_tokens': 5, 'cached_input_tokens': 0, 'output_tokens': 3}}):\n"
                 "    print(json.dumps(e))\n")
    monkeypatch.setenv("BLAST_CAPTURE", capture)

    def popen(argv, **kw):
        return subprocess.Popen([str(review.bin / "codex")], **kw)

    monkeypatch.setattr(agent_runner, "run", functools.partial(agent_runner.run, popen=popen))
    review.run(MODEL, codex_exec(MODEL), author="codex-reviewer")
    used = LocalBus(review.home).read("extract", types=["usage.observed"])
    assert len(used[0]) == published, used


@darwin
@pytest.mark.parametrize("capture, streams", [("proxy", True), ("off", False), ("native", True)])
def test_isolated_claude_streams_unless_off(tmp_path, monkeypatch, capture, streams):
    """Claude under SRT loses its usage without native streaming, so a proxy or native capture streams
    it; ``off`` still asks for nothing."""
    review = Review(tmp_path, monkeypatch, role=EXPLORER)
    claude_explorer(review)
    fake_claude(review)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", OAUTH)
    unsandboxed_srt(tmp_path, monkeypatch)
    monkeypatch.setenv("BLAST_CAPTURE", capture)
    tokens = launched_command(review, monkeypatch, lambda ctx: role_spec(EXPLORER).command(ctx), CLAUDE_MODEL,
                              "claude-explorer")
    assert ("stream-json" in tokens) == streams, tokens


def test_claude_srt_policy_still_needs_scoped_tools():
    """Red through the Claude gate (run_policy refuses srt today). Once Claude may run under SRT, a
    non-MCP tool surface must still be refused as not enforceable."""
    from dataclasses import replace

    from blast.setup.fleet import builtin_coding_fleet
    from policy_helpers import run_policy

    role = builtin_coding_fleet().roles[EXPLORER]
    policy = run_policy(role, runtime="claude", isolated=True)
    with pytest.raises(ValueError, match="not enforceable"):
        isolation.enforcement(replace(policy, tool_surface="runtime"), "claude")
