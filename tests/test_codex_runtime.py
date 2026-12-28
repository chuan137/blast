"""CodexRuntime (blast/agents/runtimes.py) on the reviewer role, policy t68.25: sandbox
``workspace-write`` in a scratch run dir with BLAST_HOME as the one extra writable root (board
write option (c)), a denylist rules file in a per-run CODEX_HOME, the shared Stop hook passed
inline, tokens-only cost, ``codex-reviewer`` as author, and resume only within one runtime."""
import json
import os
import sys
from datetime import datetime, timezone
from functools import partial
from pathlib import Path

import pytest

from blast.agents import EXPLORER, REVIEWER, REVIEWER_AUTHOR
from blast.agents import roles
from blast.agents import runner as agent_runner
from blast.agents.runner import RoleSpec, RunAssignment, RunContext
from blast.agents.runs import last_session, run_runtime
from blast.agents.proxycost import _rates
from blast.agents.runtimes import (CLAUDE, CODEX, CODEX_RATES, ClaudeRuntime, CodexRuntime, codex_cost,
                                   codex_rates, codex_rules, is_codex, is_codex_srt, runtime_for)
from blast.agents.traits import default_role_traits
from blast.setup import config
from blast.setup.fleet import builtin_coding_fleet, clear_cache, load_fleet
from blast.core.items import Item, ItemRejected, model_allowed, over_budget, run_cost
from blast.core.items.validate import validate_add
from blast.setup.projects import add_root
from blast.setup.settings import check_role_models, model_roles
from policy_helpers import run_policy
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine, reviewer_spec, role_spec


def _ctx(home: Path, *, resume=False, model="codex", work=None, role=REVIEWER) -> RunContext:
    work = work or {"kind": "item", "item": "r", "title": "R"}
    policy = run_policy(builtin_coding_fleet().roles[role], "comment" if work["kind"] == "comment" else "normal",
                       runtime="codex")
    return RunContext(home=home, project="p", task="t1", role=role, author="codex-reviewer", cwd="/repo",
                      work=work, session_id="th-1", resume=resume, model=model, item="r", policy=policy)


# -- selection, author, validation --------------------------------------------------------

def test_runtime_for_picks_codex_only_for_the_codex_alias():
    assert runtime_for("codex") is CODEX and runtime_for("codex:gpt-5") is CODEX
    for m in (None, "", "opus", "haiku", "codexx", "gpt-5", "claude-opus-4-1"):
        assert runtime_for(m) is CLAUDE and not is_codex(m)


def test_codex_srt_runs_and_is_priced_as_codex(tmp_path):
    for m in ("codex-srt", "codex-srt:gpt-6.2-sol"):
        assert runtime_for(m) is CODEX and is_codex(m) and is_codex_srt(m), m
    for m in (None, "codex", "codex:gpt-6.2-sol", "codex-srtx", "opus"):
        assert not is_codex_srt(m), m
    for m in ("gpt-6.2-sol", "gpt-5-mini"):
        assert codex_rates(f"codex-srt:{m}") == codex_rates(f"codex:{m}"), m
        priced = _rates(tmp_path, f"codex-srt:{m}", {})
        assert priced and priced == _rates(tmp_path, f"codex:{m}", {}), m
    assert run_runtime({"model": "codex-srt:gpt-6.2-sol"}) == "codex"


def test_author_is_codex_reviewer():
    assert CodexRuntime.author(REVIEWER_AUTHOR) == "codex-reviewer"
    assert CodexRuntime.author("bot") == "bot"
    assert ClaudeRuntime.author(REVIEWER_AUTHOR) == REVIEWER_AUTHOR


READ_ONLY_ROLES = ("planner", "explorer", "reviewer")


def _task(entries=(), cap=None):
    return {"task": "t1", "entries": list(entries), "patches": {}, "max_cost_usd": cap}


def test_codex_is_accepted_on_every_read_only_role_and_in_settings():
    for role in READ_ONLY_ROLES:
        assert "codex" in model_roles()[role], role
        for name in ("codex", "codex:gpt-5"):
            assert check_role_models({role: name}) == {role: name}
            key = f"roles.{role}.model"
            assert config.check_config_changes({key: name}) == {key: name}
    for role, r in builtin_coding_fleet().worker_roles().items():
        assert ("codex" in r.models) == (not r.writes), role


@pytest.mark.parametrize("role", ["explorer", "reviewer"])
@pytest.mark.parametrize("name", ["codex", "codex:gpt-5"])
def test_items_inherit_the_role_model(role, name):
    it = Item(key="a", title="A", role=role, model=name)
    with pytest.raises(ItemRejected, match="project settings"):
        validate_add(_task(), [it], roles=default_role_traits())


@pytest.mark.parametrize("name", ["codex", "codex:gpt-5"])
def test_implementer_still_rejects_codex_with_a_clear_error(name):
    it = Item(key="a", title="A", role="implementer", model=name)
    with pytest.raises(ItemRejected, match="project settings"):
        validate_add(_task(), [it], roles=default_role_traits())
    with pytest.raises(ValueError, match="implementer"):
        check_role_models({"implementer": name})
    with pytest.raises(ValueError):
        config.check_config_changes({"roles.implementer.model": name})


def test_codex_model_naming_is_strict():
    assert model_allowed("codex:gpt-5", ("opus", "codex")) and model_allowed("codex", ("codex",))
    for bad in ("codex:", "codexx", "codex-gpt", "gpt-5"):
        assert not model_allowed(bad, ("opus", "codex")), bad
    assert not model_allowed("codex:gpt-5", ("opus", "sonnet"))


def test_the_reviewer_offers_its_two_codex_models_as_plain_codex():
    names = ("codex:gpt-6.2-sol", "codex:gpt-6.2-astra")
    for name in names:
        assert check_role_models({"reviewer": name}) == {"reviewer": name}
    with pytest.raises(ValueError, match="reviewer"):
        check_role_models({"reviewer": "codex:"})
    # a role without the codex base offers no codex model; the isolation is the role's declaration, not a name
    for role in set(model_roles()) - {"reviewer"}:
        if any(m.partition(":")[0] == "codex" for m in model_roles()[role]):
            continue
        for name in names:
            with pytest.raises(ValueError, match=f"role '{role}' runs on .*, not '{name}'"):
                check_role_models({role: name})
            with pytest.raises(ValueError, match=f"roles.{role}.model must be one of"):
                config.check_config_changes({f"roles.{role}.model": name})


def test_claude_model_lists_are_unchanged():
    claude = {r: tuple(m for m in ms if m.partition(":")[0] not in ("codex", "codex-srt", "copilot"))
              for r, ms in model_roles().items()}
    assert claude == {"explorer": ("haiku", "sonnet", "opus"), "implementer": ("sonnet", "opus"),
                      "reviewer": ("haiku", "sonnet", "opus"), "planner": ("haiku", "sonnet", "opus"),
                      "tester": ("haiku", "sonnet")}
    with pytest.raises(ItemRejected):
        validate_add(_task(), [Item(key="a", title="A", role="implementer", model="haiku")], roles=default_role_traits())


def test_a_codex_run_without_cost_counts_as_zero_toward_the_cap():
    entries = [{"id": "t1#1", "kind": "event", "action": "AGENT_FINISHED", "outcome": "ok", "cost_usd": None},
               {"id": "t1#2", "kind": "event", "action": "AGENT_FINISHED", "outcome": "ok"},
               {"id": "t1#3", "kind": "event", "action": "AGENT_FINISHED", "outcome": "ok", "cost_usd": 0.5}]
    assert run_cost(entries) == 0.5
    assert not over_budget(_task(entries, cap=1.0)) and over_budget(_task(entries, cap=0.5))
    assert not over_budget(_task(entries[:2], cap=0.01))


def _comment_work():
    return {"kind": "comment", "item": "ask1", "question": "Q?", "by": "x",
            "reply": {"reply": "t1.9", "text": "Why?", "author": "human", "fresh": False, "refs": [], "earlier": []}}


@pytest.mark.parametrize("spec,role", [(partial(role_spec, "planner"), "planner"), (partial(role_spec, EXPLORER), EXPLORER),
                                       (reviewer_spec, REVIEWER)])
@pytest.mark.parametrize("resume", [True, False])
def test_comment_turns_of_read_only_roles_run_on_codex(tmp_path, spec, role, resume):
    cmd = spec(model="codex").command(_ctx(tmp_path, resume=resume, model=None, work=_comment_work(), role=role))
    assert cmd[:2] == ["codex", "exec"] and ("resume" in cmd[:3]) == resume
    assert "--max-budget-usd" not in cmd and "--allowed-tools" not in cmd  # COMMENT_BUDGET_USD has no Codex flag
    joined = " ".join(cmd)  # no shell and nothing writable: the board goes through the scoped tools
    assert ("sandbox_mode=read-only" if resume else "-s read-only") in joined
    assert "sandbox_workspace_write.writable_roots=[]" in cmd
    assert "features.shell_tool=false" in cmd and "agents.enabled=false" in cmd


@pytest.mark.parametrize("spec,role", [(partial(role_spec, EXPLORER), EXPLORER)])
def test_item_turns_of_read_only_roles_run_on_codex(tmp_path, spec, role):
    work = {"kind": "item", "item": "e", "title": "E", "role": role, "payload": {}, "items": [], "task": {},
            "after": [], "final": False, "retry_note": None, "reply": None, "entry": None}
    codex = spec().command(_ctx(tmp_path, model="codex:gpt-5", work=work, role=role))
    assert codex[:2] == ["codex", "exec"] and "gpt-5" in codex
    claude = spec().command(_ctx(tmp_path, model="opus", work=work, role=role))
    assert claude[:2] == ["claude", "-p"]


# -- command ------------------------------------------------------------------------------

def test_fresh_reviewer_command(tmp_path):
    ctx = _ctx(tmp_path)
    cmd = reviewer_spec().command(ctx)
    home = str(tmp_path.resolve())
    run_dir = str(tmp_path.resolve() / "runs" / "p" / "t1" / REVIEWER)
    assert cmd[:2] == ["codex", "exec"]
    assert cmd[2:8] == ["--json", "--skip-git-repo-check", "--ignore-user-config",
                        "-c", "approval_policy=never", "-c"]
    i = cmd.index("-s")
    assert cmd[i + 1] == "read-only" and cmd[cmd.index("-C") + 1] == run_dir
    assert "sandbox_workspace_write.writable_roots=[]" in cmd
    assert "sandbox_workspace_write.exclude_slash_tmp=true" in cmd
    assert "sandbox_workspace_write.exclude_tmpdir_env_var=true" in cmd
    assert any(a.startswith("developer_instructions=") for a in cmd)
    assert "--dangerously-bypass-hook-trust" in cmd
    hook = next(a for a in cmd if a.startswith("hooks.Stop="))
    assert "blast.agents hook-stop reviewer" in hook and "timeout = 30" in hook
    assert "-m" not in cmd and "resume" not in cmd
    assert "--allowed-tools" not in cmd and "-p" not in cmd  # no Claude flags
    assert cmd[-1] != "th-1" and "th-1" not in cmd
    assert CodexRuntime.prompt_of(cmd) == cmd[-1]


def test_resume_command_names_the_thread_and_the_model(tmp_path):
    cmd = reviewer_spec().command(_ctx(tmp_path, resume=True, model="codex:gpt-5"))
    assert cmd[:3] == ["codex", "exec", "resume"]
    assert "-C" not in cmd and "sandbox_mode=read-only" in cmd
    assert cmd[cmd.index("-m") + 1] == "gpt-5"
    assert cmd[-2] == "th-1"
    assert "sandbox_workspace_write.exclude_slash_tmp=true" in cmd
    assert "sandbox_workspace_write.exclude_tmpdir_env_var=true" in cmd


def test_comment_turn_runs_on_codex_too(tmp_path):
    work = {"kind": "comment", "item": "ask1", "question": "Q?", "by": "r",
            "reply": {"reply": "t1.9", "text": "Why?", "author": "human", "fresh": False, "refs": [], "earlier": []}}
    cmd = reviewer_spec().command(_ctx(tmp_path, resume=True, work=work))
    assert cmd[:3] == ["codex", "exec", "resume"] and "--max-budget-usd" not in cmd


def test_claude_bin_is_not_used_as_the_codex_binary(tmp_path):
    assert reviewer_spec(claude_bin="/bin/claude-x").command(_ctx(tmp_path))[0] == "codex"
    assert reviewer_spec(claude_bin="/x/codex-dev").command(_ctx(tmp_path))[0] == "/x/codex-dev"


def test_claude_reviewer_command_is_unchanged_by_codex(tmp_path):
    cmd = reviewer_spec().command(_ctx(tmp_path, model="opus"))
    assert cmd[:2] == ["claude", "-p"] and cmd[cmd.index("--model") + 1] == "opus"


def test_hook_args_inline_toml():
    hook = ClaudeRuntime.stop_hook('/py -m blast.agents hook-stop reviewer "x"')
    assert CodexRuntime.hook_args(hook) == [
        "--dangerously-bypass-hook-trust", "-c",
        'hooks.Stop=[{hooks = [{type = "command", command = "/py -m blast.agents hook-stop reviewer \\"x\\"", timeout = 30}]}]']
    assert CodexRuntime.hook_args({}) == []


# -- environment --------------------------------------------------------------------------

def test_prepare_env_builds_codex_home_with_rules_and_auth(tmp_path):
    user = tmp_path / "user_codex"
    user.mkdir()
    (user / "auth.json").write_text("{}")
    ctx = _ctx(tmp_path / "bh")
    env = CodexRuntime.prepare_env(ctx, {"CODEX_HOME": str(user), "KEEP": "1"})
    home = CodexRuntime.codex_home(ctx)
    assert env["CODEX_HOME"] == str(home) and env["KEEP"] == "1"
    assert env["TMPPREFIX"] == str(home.parent / "zsh")
    assert (home / "rules" / "blast.rules").read_text() == codex_rules()
    assert (home / "auth.json").is_symlink() and (home / "auth.json").resolve() == (user / "auth.json").resolve()
    assert CodexRuntime.spawn_cwd(ctx) == str(CodexRuntime.run_dir(ctx)) and Path(CodexRuntime.spawn_cwd(ctx)).is_dir()
    # idempotent: a second run of the role on the task reuses the home
    assert CodexRuntime.prepare_env(ctx, {"CODEX_HOME": str(user)})["CODEX_HOME"] == str(home)


def test_rules_forbid_commit_push_add_and_rm():
    text = codex_rules()
    for pat in ('["git", "commit"]', '["git", "push"]', '["git", "add"]', '["rm"]'):
        assert f"prefix_rule(pattern={pat}, decision=\"forbidden\"" in text


def test_claude_env_and_cwd_are_untouched():
    env = {"A": "1"}
    assert ClaudeRuntime.prepare_env(None, env) is env


# -- parsing ------------------------------------------------------------------------------

def _jsonl(*events) -> str:
    return "\n".join(json.dumps(e) for e in events) + "\n"


OK = _jsonl({"type": "thread.started", "thread_id": "th-9"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "first"}},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
            {"type": "turn.completed", "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 7}})


def test_parse_success_maps_thread_message_and_tokens_without_cost():
    res = CodexRuntime.parse_result("noise\n" + OK, "", 0)
    assert res == {"session_id": "th-9", "is_error": False, "subtype": "success", "result": "done",
                   "usage": {"input_tokens": 60, "cache_read_input_tokens": 40, "output_tokens": 7}}
    assert "total_cost_usd" not in res
    assert agent_runner._usage(res) == {"in": 60, "cache_read": 40, "out": 7}


@pytest.mark.parametrize("stdout,stderr,rc,subtype", [
    (_jsonl({"type": "thread.started", "thread_id": "t"}, {"type": "turn.failed", "error": {"message": "bad"}}), "", 1, "turn_failed"),
    (_jsonl({"type": "error", "message": "net"}), "", 0, "turn_failed"),
    (OK, "", 2, "exit_2"),
    (_jsonl({"type": "thread.started", "thread_id": "t"}), "", 0, "no_result"),
    ("", "Error: no rollout found for thread id th-1 (resume)", 1, "resume_failed"),
    ("", "boom", 1, "exit_1"),
    (None, None, None, "exit_None"),
])
def test_parse_failures(stdout, stderr, rc, subtype):
    res = CodexRuntime.parse_result(stdout, stderr, rc)
    assert res["is_error"] is True and res["subtype"] == subtype


# -- resume only within a runtime ----------------------------------------------------------

@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


def test_run_runtime_reads_the_started_model():
    assert run_runtime({"model": "codex"}) == "codex" and run_runtime({"model": "codex:gpt-5"}) == "codex"
    assert run_runtime({}) == "claude" and run_runtime({"model": "opus"}) == "claude"


def test_sessions_resume_only_within_the_same_runtime(engine):
    engine.declare_task("t1", title="R")
    launch = lambda sid, model: (lambda t, tasks: {"pid": 1, "session_id": sid, "model": model})  # noqa: E731
    s = engine.start_run("t1", REVIEWER, launch("claude-s", "opus"), timeout=60, cwd="/repo")
    engine.finish_run("t1", s["id"], "ok")
    entries = engine.get_blackboard_state("t1")["entries"]
    assert last_session(entries, REVIEWER, "/repo", runtime="claude") == ("claude-s", 1)
    assert last_session(entries, REVIEWER, "/repo", runtime="codex") is None
    assert last_session(entries, REVIEWER, "/repo") == ("claude-s", 1)  # no filter: as before
    s = engine.start_run("t1", REVIEWER, launch("tmp", "codex"), timeout=60, cwd="/repo")
    engine.finish_run("t1", s["id"], "ok", session_id="th-1")
    entries = engine.get_blackboard_state("t1")["entries"]
    assert last_session(entries, REVIEWER, "/repo", runtime="codex") == ("th-1", 1)
    assert last_session(entries, REVIEWER, "/repo", runtime="claude") is None  # latest is codex: fresh


# -- end to end through the runner ---------------------------------------------------------

FAKE_CODEX = """
import json, os, sys
from pathlib import Path
out = Path(os.environ["OUT"])
n = len(list(out.glob("call-*"))) + 1
(out / f"call-{n}.json").write_text(json.dumps({"cwd": os.getcwd(), "argv": sys.argv[1:],
                                                 "codex_home": os.environ.get("CODEX_HOME"),
                                                 "author": os.environ.get("BLAST_AUTHOR")}))
print(json.dumps({"type": "thread.started", "thread_id": "th-42"}))
print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": f"run {n}"}}))
print(json.dumps({"type": "turn.completed",
                  "usage": {"input_tokens": 100 * n, "cached_input_tokens": 10 * n, "output_tokens": 5 * n}}))
"""


def test_codex_reviewer_run_end_to_end(tmp_path, engine, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    out = tmp_path / "out"
    out.mkdir()
    user = tmp_path / "user_codex"
    user.mkdir()
    engine.declare_task("t1", title="R")

    def env(ctx):
        return {**os.environ, "BLAST_HOME": str(ctx.home), "BLAST_PROJECT": ctx.project, "BLAST_TASK": ctx.task,
                "BLAST_AUTHOR": ctx.author, "OUT": str(out), "CODEX_HOME": str(user)}

    def command(ctx):
        built = CODEX.build_command(ctx, prompt="Review.", system="S", hook=roles.hook_settings(REVIEWER),
                                    model=ctx.model or "codex")
        return [sys.executable, "-c", FAKE_CODEX, *built[1:]]  # the real argv, run by a fake codex

    spec = RoleSpec(name=REVIEWER, author=REVIEWER_AUTHOR, timeout=30, env=env, model="codex",
                    command=command, warm_start=True)
    assignment = RunAssignment(task="t1", cwd=str(root), work={"kind": "assigned"})
    first = agent_runner.run(tmp_path, TEST_PROJECT, assignment, spec)
    second = agent_runner.run(tmp_path, TEST_PROJECT, assignment, spec)
    assert first["outcome"] == second["outcome"] == "ok", engine.get_blackboard_state("t1")["entries"][-1]["data"]
    assert first["session_id"] == second["session_id"] == "th-42" and second["resumed"] is True

    calls = [json.loads((out / f"call-{n}.json").read_text()) for n in (1, 2)]
    run_dir = str((tmp_path / "runs" / TEST_PROJECT / "t1" / REVIEWER).resolve())
    for c in calls:
        assert os.path.realpath(c["cwd"]) == os.path.realpath(run_dir)
        assert c["codex_home"] == run_dir + "/codex_home" and c["author"] == "codex-reviewer"
    assert calls[0]["argv"][0] == "exec" and calls[1]["argv"][:2] == ["exec", "resume"]
    assert calls[1]["argv"][-2] == "th-42"

    entries = engine.get_blackboard_state("t1")["entries"]
    started = [e for e in entries if e["action"] == "AGENT_STARTED"]
    finished = [e for e in entries if e["action"] == "AGENT_FINISHED"]
    assert {e["author"] for e in started} == {"codex-reviewer"} and {e["model"] for e in started} == {"codex"}
    # tokens only from Codex: each run's cost is the estimate of its own tokens at the bare codex row
    est = (90 * 1.25 + 10 * 0.125 + 5 * 10.0) / 1e6
    assert [f.get("cost_usd") for f in finished] == [pytest.approx(est), pytest.approx(est)]
    assert all(f["data"]["cost_estimated"] is True for f in finished)
    assert finished[0]["data"]["cost_rates"] == {"input": 1.25, "cached_input": 0.125, "output": 10.0}
    assert "session_total_cost_usd" not in finished[1]["data"]
    assert first["cost_usd"] == pytest.approx(est) and run_cost(entries) == pytest.approx(2 * est)
    assert finished[0]["data"]["usage"] == {"in": 90, "cache_read": 10, "out": 5}
    # the second turn's usage is the thread's growth; its cumulative total is kept beside it
    assert finished[1]["data"]["usage"] == {"in": 90, "cache_read": 10, "out": 5}
    assert finished[1]["data"]["session_usage"] == {"in": 180, "cache_read": 20, "out": 10}
    assert finished[1]["data"]["result"] == "run 2"


def test_non_codex_roles_still_build_claude(tmp_path):
    ctx = _ctx(tmp_path, model="opus", role=EXPLORER, work={"kind": "item", "item": "e", "title": "E"})
    assert role_spec(EXPLORER).command(ctx)[:2] == ["claude", "-p"]


# -- estimated cost -----------------------------------------------------------------------

def test_estimate_prices_uncached_cached_and_output_tokens():
    rates = codex_rates("codex")
    assert rates == CODEX_RATES["codex"] == (1.25, 0.125, 10.0)
    # 1M uncached in, 2M cached in, 0.5M out
    assert codex_cost({"in": 1_000_000, "cache_read": 2_000_000, "out": 500_000}, rates) == pytest.approx(
        1.25 + 2 * 0.125 + 0.5 * 10.0)
    # the t69.21 probe: 44916 input of which 37504 cached, 133 out (parse_result splits uncached off)
    assert codex_cost({"in": 44916 - 37504, "cache_read": 37504, "out": 133}, rates) == pytest.approx(
        (7412 * 1.25 + 37504 * 0.125 + 133 * 10.0) / 1e6)
    assert codex_cost({}, rates) == 0.0


def test_unknown_codex_model_falls_back_to_the_codex_row_and_overrides_replace_columns():
    assert codex_rates("codex:gpt-unknown-9") == CODEX_RATES["codex"]
    assert codex_rates(None) == CODEX_RATES["codex"]
    assert codex_rates("codex:gpt-5-mini") == CODEX_RATES["codex:gpt-5-mini"] != CODEX_RATES["codex"]
    assert codex_rates("codex:gpt-5-mini", {"output": 3}) == (0.25, 0.025, 3.0)
    assert codex_rates("codex", {"input": True, "output": "x"}) == CODEX_RATES["codex"]  # junk is ignored


def test_only_codex_estimates_and_config_defaults_match_the_table(tmp_path):
    assert CodexRuntime.estimates_cost is True and ClaudeRuntime.estimates_cost is False
    d = config.defaults()
    assert (d["codex_rates.input"], d["codex_rates.cached_input"], d["codex_rates.output"]) == CODEX_RATES["codex"]
    assert config.codex_rate_overrides(tmp_path) == {}  # defaults are no override
    config.write_config(tmp_path, {"codex_rates": {"output": 20}})
    assert config.codex_rate_overrides(tmp_path) == {"output": 20.0}
    with pytest.raises(ValueError):
        config.check_config_changes({"codex_rates.input": -1})


def test_codex_spend_trips_max_cost_usd(tmp_path, engine, monkeypatch):
    root = tmp_path / "repo"
    root.mkdir()
    add_root(tmp_path, TEST_PROJECT, str(root))
    out = tmp_path / "out"
    out.mkdir()
    user = tmp_path / "user_codex"
    user.mkdir()
    engine.declare_task("t1", title="R")
    # rates set in settings.json override the table; large so one run's estimate is well above zero
    config.write_config(tmp_path, {"codex_rates": {"input": 1000, "cached_input": 100, "output": 10000}})

    def env(ctx):
        return {**os.environ, "BLAST_HOME": str(ctx.home), "BLAST_PROJECT": ctx.project, "BLAST_TASK": ctx.task,
                "BLAST_AUTHOR": ctx.author, "OUT": str(out), "CODEX_HOME": str(user)}

    def command(ctx):
        built = CODEX.build_command(ctx, prompt="Review.", system="S", hook=roles.hook_settings(REVIEWER),
                                    model=ctx.model)
        return [sys.executable, "-c", FAKE_CODEX, *built[1:]]

    spec = RoleSpec(name=REVIEWER, author=REVIEWER_AUTHOR, timeout=30, env=env, model="codex:gpt-unknown",
                    command=command, warm_start=True)
    assignment = RunAssignment(task="t1", cwd=str(root), work={"kind": "assigned"})
    first = agent_runner.run(tmp_path, TEST_PROJECT, assignment, spec)
    assert first["outcome"] == "ok"
    est = (90 * 1000 + 10 * 100 + 5 * 10000) / 1e6  # 0.141
    entries = engine.get_blackboard_state("t1")["entries"]
    fin = [e for e in entries if e["action"] == "AGENT_FINISHED"][-1]
    assert fin["cost_usd"] == pytest.approx(est) and fin["data"]["cost_estimated"] is True
    assert fin["data"]["cost_rates"] == {"input": 1000.0, "cached_input": 100.0, "output": 10000.0}
    assert not over_budget(_task(entries, cap=0.2)) and over_budget(_task(entries, cap=0.14))
    second = agent_runner.run(tmp_path, TEST_PROJECT, assignment, spec)  # resume: priced on the growth only
    assert second["resumed"] is True and second["cost_usd"] == pytest.approx(est)
    entries = engine.get_blackboard_state("t1")["entries"]
    assert run_cost(entries) == pytest.approx(2 * est) and over_budget(_task(entries, cap=0.2))


@pytest.mark.parametrize("resume", [False, True])
def test_effort_reaches_both_runtime_commands(tmp_path, resume):
    ctx = _ctx(tmp_path, resume=resume)
    ctx.effort = "high"
    args = dict(prompt="run", system="role", tools="", allowed=[], hook={}, model=None)
    cmd = CLAUDE.build_command(ctx, **args)
    assert cmd[cmd.index("--effort") + 1] == "high"
    assert 'model_reasoning_effort="high"' in CODEX.build_command(ctx, **args)


def test_last_ctx_tokens_reads_this_runs_latest_call_from_the_threads_rollout(tmp_path):
    ctx = _ctx(tmp_path)
    assert CodexRuntime.last_ctx_tokens(ctx, "th-1", 0) is None
    day = CodexRuntime.codex_home(ctx) / "sessions" / "2026" / "12" / "14"
    day.mkdir(parents=True)

    def count(n, second):
        return json.dumps({"timestamp": f"2026-12-14T00:00:{second:02d}.000Z", "type": "event_msg", "payload": {
            "type": "token_count", "info": {"last_token_usage": {"input_tokens": n}}}})

    (day / "rollout-2026-12-14T00-00-00-th-1.jsonl").write_text(
        "\n".join([count(100, 1), 'broken "token_count"', count(250, 2), '{"type": "other"}']) + "\n")
    start = datetime(2026, 12, 14, tzinfo=timezone.utc).timestamp()
    assert CodexRuntime.last_ctx_tokens(ctx, "th-1", start) == 250
    assert CodexRuntime.last_ctx_tokens(ctx, "th-1", start + 30) is None  # a resume that made no call
    assert CodexRuntime.last_ctx_tokens(ctx, "th-2", start) is None
    assert CodexRuntime.first_call(ctx, "th-1", start) == {}  # no cached count recorded
    (day / "rollout-2026-12-14T00-00-00-th-3.jsonl").write_text("\n".join(
        count(n, 1).replace('"input_tokens"', f'"cached_input_tokens": {c}, "input_tokens"')
        for n, c in ((100, 40), (250, 200))) + "\n")
    assert CodexRuntime.first_call(ctx, "th-3", start) == {"first_call_in": 60, "first_call_cr": 40}


def test_a_codex_role_with_a_shell_keeps_its_board_writes(tmp_path):
    ctx = _ctx(tmp_path, role=EXPLORER)
    cmd = CodexRuntime().build_command(ctx, prompt="P", system="S")
    assert cmd[cmd.index("-s") + 1] == "workspace-write"
    assert f"sandbox_workspace_write.writable_roots={json.dumps([str(tmp_path.resolve())])}" in cmd
    assert "features.shell_tool=false" not in cmd and not any(a.startswith("mcp_servers.") for a in cmd)
    assert cmd[-1].startswith("The repository is at /repo")
    ctx.policy = None
    with pytest.raises(ValueError, match="needs its sandbox policy"):
        CodexRuntime().build_command(ctx, prompt="P", system="S")


# -- the isolation field replaces the codex-srt marker (P3): same runtime, pricing and snapshot ---

def _user_reviewer(home, body):
    """A user fleet that extends the coding fleet and overrides the reviewer with ``body`` (YAML)."""
    fdir = home / "fleets" / "mine"
    (fdir / "roles" / "reviewer").mkdir(parents=True, exist_ok=True)
    (fdir / "fleet.yaml").write_text("name: mine\nversion: 1\nextends: coding\n")
    (fdir / "roles" / "reviewer" / "role.yaml").write_text(f"schema: role.blast/v1\nname: reviewer\n{body}")
    clear_cache()
    return load_fleet("mine", home).roles["reviewer"]


def test_codex_model_with_isolation_srt_matches_the_old_codex_srt_marker(tmp_path):
    old, new = "codex-srt:gpt-6.2-sol", "codex:gpt-6.2-sol"
    assert runtime_for(old) is runtime_for(new) is CODEX
    assert codex_rates(old) == codex_rates(new)
    assert _rates(tmp_path, old, {}) == _rates(tmp_path, new, {})
    role = _user_reviewer(tmp_path / "new", "models: [codex:gpt-6.2-sol]\nisolation: srt\n")
    assert role.isolation == "srt"  # the field carries the isolation, not the model name
    builtin = builtin_coding_fleet().roles[REVIEWER]
    old_policy = run_policy(builtin, runtime="codex", isolated=is_codex_srt(old))
    assert run_policy(role, runtime="codex").snapshot() == old_policy.snapshot()


def test_codex_srt_marker_with_isolation_none_is_refused(tmp_path):
    with pytest.raises(ValueError, match=r"codex-srt.*isolation|isolation.*codex-srt"):
        _user_reviewer(tmp_path, "models: [codex-srt:gpt-6.2-sol]\nisolation: none\n")


def test_bare_codex_srt_stays_fail_closed_under_the_new_field(tmp_path):
    role = _user_reviewer(tmp_path, "isolation: srt\n")
    assert role.isolation == "srt"
    with pytest.raises(ValueError, match="codex-srt"):
        check_role_models({"reviewer": "codex-srt"}, load_fleet("mine", tmp_path))


# -- the memory index in a Codex command (feature): developer_instructions, and under SRT ------------

@pytest.mark.feature
def test_codex_developer_instructions_carry_the_index_only_when_switched_on(tmp_path):
    from index_fakes import INDEX_LINE, add_index_memory, set_index_inject
    from fakes import TEST_PROJECT, FakeEmbedder, bound_engine as _bound
    from dataclasses import replace

    for on in (False, True):
        home = tmp_path / ("on" if on else "off")
        home.mkdir()
        add_index_memory(_bound(str(home), FakeEmbedder()), TEST_PROJECT)
        set_index_inject(home, on)
        ctx = replace(_ctx(home, model="codex:gpt-5", role=EXPLORER), project=TEST_PROJECT)
        cmd = partial(role_spec, EXPLORER)().command(ctx)
        dev = next(a for a in cmd if a.startswith("developer_instructions="))
        assert (INDEX_LINE in dev) is on


@pytest.mark.feature
def test_codex_command_under_srt_wrapping_still_carries_the_index(tmp_path):
    from index_fakes import INDEX_LINE, add_index_memory, set_index_inject
    from fakes import TEST_PROJECT, FakeEmbedder, bound_engine as _bound
    from dataclasses import replace

    add_index_memory(_bound(str(tmp_path), FakeEmbedder()), TEST_PROJECT)
    set_index_inject(tmp_path, True)
    ctx = replace(_ctx(tmp_path, model="codex:gpt-5", role="implementer"), project=TEST_PROJECT)
    cmd = role_spec("implementer").command(ctx)
    wrapped = CodexRuntime.wrap_command(cmd, "/opt/srt/codex", "http://127.0.0.1:9", "TOKEN")
    dev = next(a for a in wrapped if a.startswith("developer_instructions="))
    assert INDEX_LINE in dev
