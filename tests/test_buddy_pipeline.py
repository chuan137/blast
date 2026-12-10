"""Buddy's background pipeline (docs/design/buddy-pipeline-plan.md Phase 2): the two watermarks, the scanner's
signals, the deferred queue and ``blast buddy``. No model is run."""
import json

import pytest

from blast import BlastEngine, server
from blast.agents import buddy
from blast.agents.buddy_pipeline import (BuddyGate, BuddyPipeline, BuddyPipelineWatcher, BuddySignalScanner,
                                         PipelineState, RulesBuddyGate)
from blast.cli import main
from blast.core.projects import init_project, load_project
from blast.core.worktree_lock import cwd_tree_lock
from blast.dashboard import task_config
from blast.pipeline.engines import FunctionEngine
from test_buddy_runtime import FakeClaude, _item, _roles, _worktree_task


@pytest.fixture
def setup(tmp_path):
    repo, home = tmp_path / "repo", tmp_path / "home"
    repo.mkdir()
    home.mkdir()
    init_project(home, "p", roots=[str(repo)])
    eng = BlastEngine(home, project="p")
    eng.declare_task("t1", title="Pick a cache", goal="Land one cache layer.")
    fake = FakeClaude()
    return eng, home, repo, load_project(home, "p"), fake, buddy.BuddyRunner(home, run=fake)


def _gate(keep, mode="digest"):
    engine = FunctionEngine(lambda *_: json.dumps({"keep": keep, "mode": mode, "focus": "F", "reason": "r"}))
    return BuddyGate(engine)


def _keys(signals, kind=None):
    return [s["signal_key"] for s in signals if kind in (None, s["kind"])]


@pytest.mark.parametrize("then", ["chat", "signal"])
def test_a_dropped_signal_moves_only_gate_seq_and_the_next_turn_has_it_all(setup, then):
    eng, _, _, project, fake, runner = setup
    eng.checkpoint_task("t1", "FIRST-MARK", author="human")
    first = runner.chat(project, "t1", "start")
    seen = first["board_seq"]
    eng.checkpoint_task("t1", "SKIPPED-MARK", author="human")
    pipeline = BuddyPipeline(runner, _gate(False))
    pipeline.scanner.baseline(project, "t1", startup=False)
    signal, = pipeline.scan(project)
    assert pipeline.process(signal) == "skipped"
    assert PipelineState(project).read()["gate_seq"]["t1"] == seen + 1
    assert buddy.board_cursor(project, "t1") == seen and len(fake.calls) == 1
    assert pipeline.scan(project) == []
    if then == "chat":
        runner.chat(project, "t1", "and?")
    else:
        eng.checkpoint_task("t1", "KEPT-MARK", author="human")
        pipeline.gate = _gate(True)
        signal, = pipeline.scan(project)
        assert signal["from_seq"] == seen + 1 and pipeline.process(signal) == "done"
    prompt = fake.prompt()
    assert f'<board_delta from_seq="{seen}"' in prompt and "SKIPPED-MARK" in prompt


def test_a_gate_without_an_answer_falls_back_to_the_rules(setup):
    eng, _, _, project, _, runner = setup
    eng.checkpoint_task("t1", "M", author="human")
    gate = BuddyGate(FunctionEngine(lambda *_: "no idea"))
    signal = {"signal_key": "k", "project": "p", "task": "t1", "kind": "milestone", "from_seq": 0, "to_seq": 2}
    assert gate(project, signal)["mode"] == "digest"
    assert "<board_delta>" in gate.engine.calls[0]["prompt"]


def test_the_end_of_a_task_is_a_milestone(setup):
    eng, _, _, project, _, _ = setup
    seq = len(buddy._records(project, "t1"))
    eng.resolve_task("t1", "done", author="human")
    found = [rid for _, rid in buddy.milestones(project, "t1", seq)]
    closing = next(r["id"] for r in buddy._records(project, "t1") if r.get("action") == "RESOLVE_TASK")
    assert closing in found


def test_routine_close_with_background_references_does_not_wake_buddy(setup):
    eng, _, repo, project, _, runner = setup
    _worktree_task(eng, repo, refs=[{"type": "file", "value": "docs/reference.md"}])
    (repo / "docs").mkdir()
    (repo / "docs/reference.md").write_text("# Future work\n**[TODO]**\n")
    pipeline = BuddyPipeline(runner, RulesBuddyGate())
    pipeline.scanner.baseline(project, "t2", startup=True)
    eng.resolve_task("t2", "done", author="human")
    assert pipeline.scan(project, ["t2"]) == []


def test_anomalies_are_found_once_and_not_replayed_after_clear(setup):
    eng, _, repo, project, _, runner = setup
    eng.declare_task("t2", title="a", goal="g", worktree=True, max_cost_usd=5)
    eng.declare_task("t3", title="b", goal="g", worktree=True, max_cost_usd=5)
    for task in ("t2", "t3"):
        _item_in(eng, task, "impl")
        run = eng.claim_run(task, "implementer", lambda *_: {"pid": 1, "session_id": task}, timeout=600,
                            cwd=str(repo), item="impl", validate=lambda t: True)
        eng.finish_run(task, run["id"], "ok", data={"git": {"diff_ref": "refs/x", "files": ["a.py", "docs/x.md"]}},
                       cost_usd=4.5)
    task_config(project, "t2", state="start")
    for _ in range(2):
        eng.block_item("t2", "impl", "stuck", author="human")
        eng.retry_item("t2", "impl", author="human")
    scanner = BuddySignalScanner(clock=lambda: 4e9)
    scanner.baseline(project, "t1", startup=True)
    found = scanner.emit(project, scanner.scan(project))
    anomalies = {(s["task"], s["facts"]["subkind"]) for s in found if s["kind"] == "anomaly"}
    assert anomalies == {("t2", "stalled"), ("t2", "retry_loop"), ("t2", "budget_high"), ("t3", "budget_high"),
                         ("t3", "worktree_overlap")}
    assert next(s for s in found if s["facts"].get("subkind") == "worktree_overlap")["facts"]["files"] == ["a.py"]
    runner.clear(project, "t2")
    assert _keys(scanner.scan(project), "anomaly") == []


def _item_in(eng, task, key):
    eng.add_items(task, [{"key": key, "title": key, "role": "implementer", "goal": "g", "next": "done"}],
                  roles=_roles(), author="human")


def _drained(eng, project, wt, task="t2"):
    _item_in(eng, task, "impl")
    eng.report_item(task, "impl", "done", roles=_roles(),
                    form={"approach": "extend", "approach_reason": "r", "tests": "t", "output_lang": "en"})
    task_config(project, task, state="start")


def test_doc_drift_before_the_merge_then_after_it(setup):
    eng, _, repo, project, _, runner = setup
    for root in (repo, None):
        base = root or repo / ".worktrees" / "t2"
        if root is None:
            _worktree_task(eng, repo, refs=[{"type": "file", "value": "docs/design/a.md", "relation": "spec"}])
        (base / "docs" / "design").mkdir(parents=True, exist_ok=True)
        (base / "docs" / "design" / "a.md").write_text("# A\n\n**[TODO]**\n")
    scanner = BuddySignalScanner()
    scanner.baseline(project, "t2", startup=False)
    _drained(eng, project, repo / ".worktrees" / "t2")
    signal, = [s for s in scanner.emit(project, scanner.scan(project)) if s["kind"] == "doc_drift"]
    assert signal["facts"] == {"phase": "pre_merge", "docs": ["docs/design/a.md"]}
    assert RulesBuddyGate()(project, signal)["mode"] == "maintain_docs"
    eng.record_merge("t2", "abc", base="main", branch="blast/t2", from_sha="def", author="human")
    signal, = [s for s in scanner.scan(project) if s["kind"] == "doc_drift"]
    assert signal["facts"]["phase"] == "post_merge"
    assert RulesBuddyGate()(project, signal)["mode"] == "inspect"


def test_after_the_merge_the_main_checkout_is_read_also_with_the_worktree_kept(setup):
    eng, _, repo, project, fake, runner = setup
    wt = _worktree_task(eng, repo, refs=[{"type": "file", "value": "docs/a.md", "relation": "spec"}])
    (repo / ".worktrees" / "t2" / "docs" / "a.md").write_text("# WORKTREE-HEAD\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("# MAIN-HEAD\n\n**[TODO]**\n")
    gate = _gate(True, "maintain_docs")
    pipeline = BuddyPipeline(runner, gate)
    pipeline.scanner.baseline(project, "t2", startup=False)
    eng.record_merge("t2", "abc", base="main", branch="blast/t2", from_sha="def", author="human")
    signal, = [s for s in pipeline.scan(project, ["t2"]) if s["kind"] == "doc_drift"]
    assert pipeline.process(signal) == "done"
    cmd, cwd, _ = fake.calls[-1]
    assert cwd == str(repo.resolve()) != wt and "Write" not in cmd[cmd.index("--tools") + 1]
    prompt = gate.engine.calls[0]["prompt"]
    assert "MAIN-HEAD" in prompt and "WORKTREE-HEAD" not in prompt


def test_a_merge_that_is_history_does_not_hide_the_later_end_of_the_task(setup):
    eng, _, repo, project, _, _ = setup
    _worktree_task(eng, repo, refs=[{"type": "file", "value": "docs/a.md", "relation": "spec"}])
    (repo / "docs").mkdir()
    (repo / "docs" / "a.md").write_text("**[TODO]**\n")
    eng.record_merge("t2", "abc", base="main", branch="blast/t2", from_sha="def", author="human")
    scanner = BuddySignalScanner()
    scanner.baseline(project, "t2", startup=True)
    assert _keys(scanner.scan(project, ["t2"]), "doc_drift") == []
    eng.resolve_task("t2", "done", author="human")
    closing = next(r["id"] for r in buddy._records(project, "t2") if r.get("action") == "RESOLVE_TASK")
    assert _keys(scanner.emit(project, scanner.scan(project, ["t2"])), "doc_drift") == [
        f"doc_drift:post_merge:p:t2:{closing}"]
    assert _keys(scanner.scan(project, ["t2"]), "doc_drift") == []


def test_a_busy_tree_defers_without_holding_up_other_tasks(setup):
    eng, home, repo, project, fake, runner = setup
    wt = _worktree_task(eng, repo, refs=[{"type": "file", "value": "docs/a.md", "relation": "spec"}])
    (repo / ".worktrees" / "t2" / "docs" / "a.md").write_text("**[TODO]**\n")
    clock = [100.0]
    pipeline = BuddyPipeline(runner, RulesBuddyGate(), clock=lambda: clock[0])
    watcher = BuddyPipelineWatcher(pipeline, spawn=lambda fn: fn())
    watcher.tick(0)
    _drained(eng, project, wt)
    eng.checkpoint_task("t1", "OTHER-MARK", author="human")
    with cwd_tree_lock(home, wt, exclusive=False):
        watcher.tick(10)
        watcher.tick(12)
        kinds = lambda t: [turn["kind"] for turn in buddy.buddy_turns(project, t)]
        assert kinds("t1") == ["digest"] and "doc_sync" not in kinds("t2")
        deferred = PipelineState(project).read()["deferred"]
        assert [d["signal"]["kind"] for d in deferred] == ["doc_drift"]
        assert pipeline.cursor.load() == pipeline.bus.head("buddy.signals")
        clock[0] = 200.0
        watcher.tick(14)
        assert PipelineState(project).read()["deferred"][0]["attempts"] == 2
    clock[0] = 400.0
    watcher.tick(16)
    assert kinds("t2")[-1] == "doc_sync" and PipelineState(project).read()["deferred"] == []
    assert "<patrol_request" in fake.prompt() and "docs/a.md" in fake.prompt()


def test_cli_status_scan_and_check(setup, monkeypatch, capsys):
    eng, home, _, project, fake, _ = setup
    monkeypatch.setattr(buddy, "run_process", fake)
    args = ["--home", str(home), "--project", "p", "buddy"]
    fake.answer = 'LOOKED\n<buddy_finding>{"severity": "warn", "title": "Check it"}</buddy_finding>'

    def run(*rest):
        assert main(args + list(rest)) == 0
        return capsys.readouterr().out

    assert "no new signals" in run("scan")
    eng.checkpoint_task("t1", "M", author="human")
    assert "milestone:p:t1:" in run("scan") and "no new signals" in run("scan")
    assert "inspect" in run("check", "t1", "--focus", "FOCUS-MARK") and "FOCUS-MARK" in fake.prompt()
    out = run("status")
    assert "t1" in out and "findings=1" in out and "Check it" in out
    row, = json.loads(run("status", "--json"))["tasks"]
    assert row["board_seq"] == row["records"]
    assert "nothing new" in run("check", "t1", "--mode", "digest")
    with buddy.BuddyRunner(home)._task_lock(project, "t1", wait=False):
        assert main(args + ["check", "t1"]) == 3


def test_server_flags():
    parser = server.build_parser()
    args = parser.parse_args([])
    assert not args.no_buddy and args.buddy_gate == "claude:haiku"
    assert parser.parse_args(["--no-buddy", "--buddy-gate", "rules"]).buddy_gate == "rules"
