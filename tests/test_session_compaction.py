"""Compaction before resume: what survives a run that never starts, and ``blast set --server``."""
import json
import sys

from blast.agents import compaction
from blast.agents import runner as agent_runner
from blast.cli import main
from blast.setup import config
from test_runs import (NO_PROGRESS_AGENT, TEST_PROJECT, RunAssignment, _compacting, _ctx_tokens,
                       _is_compaction, _spec, _task, project_root)  # noqa: F401 (fixture)


def _setup(tmp_path, engine, project_root, monkeypatch):
    tid = _task(engine)
    assignment = RunAssignment(task=tid, cwd=str(project_root), work={"kind": "assigned"})
    _ctx_tokens(monkeypatch, 150000)
    calls, prompts = [], []
    spec = _spec(NO_PROGRESS_AGENT, warm_start=True)
    command = spec.command

    def capture(ctx):
        prompts.append((ctx.resume, ctx.compacted))
        return command(ctx)
    spec.command = capture
    spawn = _compacting(calls, "success")

    def run(**kw):
        calls.clear()
        return agent_runner.run(tmp_path, TEST_PROJECT, assignment, spec, popen=spawn, **kw)
    return tid, run, calls, prompts


def test_a_compaction_whose_claim_fails_is_remembered_and_not_repeated(tmp_path, engine, project_root, monkeypatch):
    tid, run, calls, prompts = _setup(tmp_path, engine, project_root, monkeypatch)
    sid = run()["session_id"]

    assert run(validate=lambda state: False)["skipped"] == "stale assignment"
    assert len(calls) == 1 and _is_compaction(calls[0])
    assert compaction.compacted_at(tmp_path, sid) > 0

    out = run()
    assert out["resumed"] is True and out["session_id"] == sid
    assert len(calls) == 1 and not _is_compaction(calls[0])  # the old 150000 does not trigger again
    assert prompts[-1] == (True, True)  # still told to send everything


def test_a_run_without_a_measurement_after_compaction_does_not_compact_again(tmp_path, engine, project_root,
                                                                             monkeypatch):
    tid, run, calls, prompts = _setup(tmp_path, engine, project_root, monkeypatch)
    run()
    _ctx_tokens(monkeypatch, None)
    run()
    assert len(calls) == 2 and _is_compaction(calls[0])
    run()
    assert len(calls) == 1 and not _is_compaction(calls[0])
    assert prompts[-1] == (True, False)  # sent again once, by the run that finished ok


def test_blast_set_server_changes_and_restores_a_session_setting(tmp_path, engine, monkeypatch, capsys):
    monkeypatch.delenv("BLAST_ITEM", raising=False)
    monkeypatch.setenv("BLAST_HOME", str(tmp_path))
    monkeypatch.setenv("BLAST_PROJECT", TEST_PROJECT)

    def setting(*values):
        args = ["set"]
        for value in values:
            args += ["--server", value]
        try:
            code = main(args)
        except SystemExit as e:
            code = e.code
        capsys.readouterr()
        return code

    assert not setting("session.compact=false", "session.compact_ctx_tokens=50000")
    values = config.values(config.read_config(tmp_path))
    assert values["session.compact"] is False and values["session.compact_ctx_tokens"] == 50000
    assert setting("session.compact_timeout=1")  # below the minimum: refused, nothing written
    assert not setting("session.compact=")
    assert json.loads((tmp_path / "settings.json").read_text()) == {"session": {"compact_ctx_tokens": 50000}}
