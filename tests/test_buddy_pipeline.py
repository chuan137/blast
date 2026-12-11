"""Buddy's background pipeline (docs/design/buddy-pipeline-plan.md Phase 2): the two watermarks, the scanner's
signals, the deferred queue and ``blast buddy``. No model is run."""
import json
import subprocess

import pytest

from blast import BlastEngine, server
from blast.agents import buddy
from blast.agents.buddy_pipeline import (BuddyGate, BuddyPipeline, BuddyPipelineWatcher, BuddySignalScanner,
                                         PipelineState, RulesBuddyGate)
from blast.cli import main
from blast.core.items import folded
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


FORM = {"approach": "extend", "approach_reason": "r", "tests": "t", "output_lang": "en"}


def _keys(signals, kind=None):
    return [s["signal_key"] for s in signals if kind in (None, s["kind"])]


def _block(eng, task, key, reason):
    _item_in(eng, task, key)
    eng.block_item(task, key, reason, author="human")


@pytest.mark.parametrize("then", ["chat", "signal"])
def test_a_dropped_signal_moves_only_gate_seq_and_the_next_turn_has_it_all(setup, then):
    eng, _, _, project, fake, runner = setup
    eng.checkpoint_task("t1", "FIRST-MARK", author="human")
    first = runner.chat(project, "t1", "start")
    seen = first["board_seq"]
    _block(eng, "t1", "one", "SKIPPED-MARK")
    pipeline = BuddyPipeline(runner, _gate(False))
    pipeline.scanner.baseline(project, "t1", startup=False)
    signal, = pipeline.scan(project)
    assert pipeline.process(signal) == "skipped"
    gated = PipelineState(project).read()["gate_seq"]["t1"]
    assert gated == len(buddy._records(project, "t1"))
    assert buddy.board_cursor(project, "t1") == seen and len(fake.calls) == 1
    assert pipeline.scan(project) == []
    if then == "chat":
        runner.chat(project, "t1", "and?")
    else:
        _block(eng, "t1", "two", "KEPT-MARK")
        pipeline.gate = _gate(True)
        signal, = pipeline.scan(project)
        assert signal["from_seq"] == gated and pipeline.process(signal) == "done"
    prompt = fake.prompt()
    assert f'<board_delta from_seq="{seen}"' in prompt and "SKIPPED-MARK" in prompt


def test_a_gate_without_an_answer_falls_back_to_the_rules(setup):
    eng, _, _, project, _, runner = setup
    eng.checkpoint_task("t1", "M", author="human")
    gate = BuddyGate(FunctionEngine(lambda *_: "no idea"))
    signal = {"signal_key": "k", "project": "p", "task": "t1", "kind": "attention", "from_seq": 0, "to_seq": 2,
              "facts": {"subkind": "blocked", "item": "impl"}}
    verdict = gate(project, signal)
    assert verdict["mode"] == "inspect" and "blocked" in verdict["focus"] and "impl" in verdict["focus"]
    assert "<board_delta>" in gate.engine.calls[0]["prompt"]


# -- A1: what triggers a turn -------------------------------------------------------------

def _attention(signals):
    return [(s["facts"]["subkind"], s["signal_key"].rsplit(":", 1)[1])
            for s in signals if s["kind"] == "attention"]


def test_routine_records_are_no_attention(setup):
    eng, _, _, project, _, runner = setup
    pipeline = BuddyPipeline(runner, RulesBuddyGate())
    pipeline.scanner.baseline(project, "t1", startup=False)
    _item_in(eng, "t1", "impl")
    _item_in(eng, "t1", "more")
    eng.report_item("t1", "impl", "done", roles=_roles(), form=FORM)
    eng.checkpoint_task("t1", "M", author="human")
    eng.record_merge("t1", "abc", base="main", branch="blast/t1", from_sha="def", author="human")
    assert [s for s in pipeline.scan(project) if s["kind"] == "attention"] == []


@pytest.mark.parametrize("failures,found", [(2, 0), (3, 1)])
def test_a_retry_loop_takes_three_failures(setup, failures, found):
    eng, _, _, project, _, _ = setup
    _item_in(eng, "t1", "impl")
    for _ in range(failures):
        eng.block_item("t1", "impl", "stuck", author="human")
        eng.retry_item("t1", "impl", author="human")
    scanner = BuddySignalScanner()
    scanner.baseline(project, "t1", startup=False)
    loops = [s for s in scanner.scan(project) if s["facts"].get("subkind") == "retry_loop"]
    assert len(loops) == found


def _question(eng, task, key="ask"):
    eng.add_items(task, [{"key": key, "title": "Which?", "role": "human", "goal": "g", "next": "done"}],
                  roles=_roles(), author="human")


@pytest.mark.parametrize("state", ["draft", "pause"])
def test_a_card_of_a_task_that_does_not_run_is_no_attention(setup, state):
    eng, _, _, project, _, _ = setup
    _question(eng, "t1")
    if state == "pause":
        task_config(project, "t1", state="start")
        task_config(project, "t1", state="pause")
    scanner = BuddySignalScanner()
    scanner.baseline(project, "t1", startup=False)
    assert _attention(scanner.scan(project)) == []


def test_a_waiting_card_is_attention_once_also_after_a_restart_but_a_todo_list_is_not(setup):
    eng, _, _, project, _, _ = setup
    eng.upsert_human_todos("t1", "Steps", [{"id": "a", "text": "A"}], roles=_roles())
    task_config(project, "t1", state="start")
    scanner = BuddySignalScanner()
    scanner.baseline(project, "t1", startup=False)
    assert _attention(scanner.scan(project)) == []
    _question(eng, "t1")
    assert _attention(scanner.emit(project, scanner.scan(project))) == [("waiting_human", "ask")]
    assert _attention(BuddySignalScanner().scan(project)) == []


def test_a_gate_that_says_digest_still_inspects_a_waiting_card(setup):
    eng, _, _, project, fake, runner = setup
    _question(eng, "t1")
    task_config(project, "t1", state="start")
    pipeline = BuddyPipeline(runner, _gate(True, "digest"))
    pipeline.scanner.baseline(project, "t1", startup=False)
    signal, = [s for s in pipeline.scan(project) if s["kind"] == "attention"]
    assert pipeline.process(signal) == "done"
    assert [t["kind"] for t in buddy.buddy_turns(project, "t1")] == ["inspect"] and len(fake.calls) == 1


# -- A2: batching and cooldown ------------------------------------------------------------

def _signal(project, key, subkind="stalled", task="t1", kind="anomaly", **facts):
    return {"signal_key": key, "project": "p", "task": task, "kind": kind, "from_seq": 0,
            "to_seq": len(buddy._records(project, task)), "facts": {"subkind": subkind, **facts}}


def _timed(setup, gate=None):
    _, _, _, project, _, runner = setup
    clock = [1000.0]
    pipeline = BuddyPipeline(runner, gate or RulesBuddyGate(), clock=lambda: clock[0])
    with PipelineState(project).edit() as s:
        s["last_turn_at"]["t1"] = 1000.0
    return pipeline, clock


def _publish(pipeline, *signals):
    for sig in signals:
        pipeline.bus.publish("buddy.signals", "signal.detected", sig, source="buddy")
    pipeline.consume()


def _queue(project):
    return PipelineState(project).read()["deferred"]


def test_signals_inside_the_cooldown_make_one_turn(setup):
    _, _, _, project, fake, _ = setup
    pipeline, clock = _timed(setup)
    for i in range(5):
        clock[0] = 1000.0 + 30 * i
        _publish(pipeline, _signal(project, f"K{i}"))
        pipeline.retry_deferred()
    clock[0] = 1179.0
    pipeline.retry_deferred()
    assert fake.calls == [] and not pipeline.pending()
    clock[0] = 1180.0
    assert pipeline.pending()
    pipeline.retry_deferred()
    assert len(fake.calls) == 1 and _queue(project) == []
    assert all(f"K{i}" in fake.prompt() for i in range(5))
    turn, = buddy.buddy_turns(project, "t1")
    assert turn["signal_keys"] == [f"K{i}" for i in range(5)]
    assert PipelineState(project).read()["last_turn_at"]["t1"] == 1180.0


def test_a_blocked_signal_runs_the_cooling_batch_at_once(setup):
    _, _, _, project, fake, _ = setup
    pipeline, _ = _timed(setup)
    _publish(pipeline, _signal(project, "SLOW"))
    pipeline.retry_deferred()
    assert fake.calls == []
    _publish(pipeline, _signal(project, "NOW", "blocked", kind="attention", item="impl"))
    pipeline.retry_deferred()
    assert len(fake.calls) == 1 and "SLOW" in fake.prompt() and "NOW" in fake.prompt()


def test_post_merge_and_inspect_are_two_turns(setup):
    _, _, _, project, fake, _ = setup
    pipeline, clock = _timed(setup)
    _publish(pipeline, _signal(project, "SLOW"),
             _signal(project, "MERGED", None, kind="doc_drift", phase="post_merge", docs=["docs/a.md"]))
    assert sorted(d["lane"] for d in _queue(project)) == ["inspect", "post_merge"]
    pipeline.retry_deferred()
    assert len(fake.calls) == 1 and "MERGED" in fake.prompt() and "SLOW" not in fake.prompt()
    clock[0] = 1200.0
    pipeline.retry_deferred()
    assert len(fake.calls) == 2 and "SLOW" in fake.prompt()


def test_each_looping_item_has_its_own_turn(setup):
    eng, _, _, project, fake, _ = setup
    _item_in(eng, "t1", "a")
    _item_in(eng, "t1", "b")
    pipeline, clock = _timed(setup)
    _publish(pipeline, _signal(project, "A", "retry_loop", item="a"), _signal(project, "B", "retry_loop", item="b"))
    clock[0] = 1180.0
    pipeline.retry_deferred()
    assert len(fake.calls) == 1  # the other one waits out the cooldown that turn began
    clock[0] = 1360.0
    pipeline.retry_deferred()
    assert len(fake.calls) == 2 and _queue(project) == []
    assert [t["signal_keys"] for t in buddy.buddy_turns(project, "t1")] == [["A"], ["B"]]


def test_a_queued_signal_survives_a_restart_once(setup):
    _, _, _, project, fake, runner = setup
    pipeline, clock = _timed(setup)
    signal = _signal(project, "KEPT")
    _publish(pipeline, signal)
    again = BuddyPipeline(runner, _gate(False), clock=lambda: clock[0])
    again.cursor.save(0)  # stopped before the cursor was saved: the event is read again, not gated again
    again.consume()
    assert [[s["signal_key"] for s in d["signals"]] for d in _queue(project)] == [["KEPT"]]
    clock[0] = 1180.0
    again.retry_deferred()
    again.consume()
    again.retry_deferred()
    assert len(fake.calls) == 1 and _queue(project) == []


def test_a_batch_a_chat_has_covered_is_dropped_unpaid(setup):
    _, _, _, project, fake, runner = setup
    pipeline, clock = _timed(setup)
    _publish(pipeline, _signal(project, "SEEN", "drained_waiting", kind="attention"))
    runner.chat(project, "t1", "what now?")
    clock[0] = 1180.0
    pipeline.retry_deferred()
    assert len(fake.calls) == 1 and _queue(project) == []


@pytest.mark.parametrize("subkind", ["waiting_human", "retry_loop"])
def test_a_card_answered_or_a_loop_passed_meanwhile_is_dropped(setup, subkind):
    eng, _, _, project, fake, _ = setup
    _item_in(eng, "t1", "impl")
    eng.report_item("t1", "impl", "done", roles=_roles(), form=FORM)
    pipeline, clock = _timed(setup)
    _publish(pipeline, _signal(project, "GONE", subkind, item="impl",
                               kind="attention" if subkind == "waiting_human" else "anomaly"))
    clock[0] = 1180.0
    pipeline.retry_deferred()
    assert fake.calls == [] and _queue(project) == []


def test_an_old_single_signal_entry_is_a_batch_of_one(setup):
    _, _, _, project, fake, _ = setup
    pipeline, _ = _timed(setup)
    signal = {**_signal(project, "OLD"), "verdict": {"keep": True, "mode": "inspect", "focus": "F", "reason": "r"}}
    with PipelineState(project).edit() as s:
        s["deferred"] = [{"signal": signal, "attempts": 2, "next_try_at": 0}]
    entry, = _queue(project)
    assert (entry["task"], entry["lane"], entry["attempts"]) == ("t1", "inspect", 2)
    assert [x["signal_key"] for x in entry["signals"]] == ["OLD"]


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
    for _ in range(3):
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
                    form=FORM)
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
    _block(eng, "t1", "other", "OTHER-MARK")
    kinds = lambda t: [turn["kind"] for turn in buddy.buddy_turns(project, t)]
    queued = lambda: [(d["lane"], d["attempts"]) for d in _queue(project)]
    with cwd_tree_lock(home, wt, exclusive=False):
        watcher.tick(10)
        watcher.tick(12)
        assert kinds("t1") == ["inspect"] and kinds("t2") == ["inspect"]
        assert queued() == [("maintain_docs", 0)]  # cooling after t2's inspection
        assert pipeline.cursor.load() == pipeline.bus.head("buddy.signals")
        clock[0] = 300.0
        watcher.tick(14)
        assert queued() == [("maintain_docs", 1)]
        assert _queue(project)[0]["next_try_at"] == 302.0
        clock[0] = 400.0
        watcher.tick(16)
        assert queued() == [("maintain_docs", 2)] and _queue(project)[0]["next_try_at"] == 404.0
    clock[0] = 500.0
    watcher.tick(18)
    assert kinds("t2")[-1] == "doc_sync" and queued() == []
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
    _block(eng, "t1", "impl", "M")
    assert "attention:blocked:p:t1:" in run("scan") and "no new signals" in run("scan")
    assert "inspect" in run("check", "t1", "--focus", "FOCUS-MARK") and "FOCUS-MARK" in fake.prompt()
    out = run("status")
    assert "t1" in out and "findings=1" in out and "Check it" in out
    row, = json.loads(run("status", "--json"))["tasks"]
    assert row["board_seq"] == row["records"]
    assert "nothing new" in run("check", "t1", "--mode", "digest")
    with PipelineState(project).edit() as s:
        s["deferred"] = [{"task": "t1", "lane": "inspect", "attempts": 0, "next_try_at": 5,
                          "signals": [_signal(project, "ONE"), _signal(project, "TWO")]}]
    out = run("status")
    assert "deferred=1" in out and "deferred inspect: ONE, TWO" in out
    row, = json.loads(run("status", "--json"))["tasks"]
    assert row["deferred"] == [{"lane": "inspect", "signal_keys": ["ONE", "TWO"], "attempts": 0, "next_try_at": 5}]
    with buddy.BuddyRunner(home)._task_lock(project, "t1", wait=False):
        assert main(args + ["check", "t1"]) == 3


# -- A3: silence and findings by issue ----------------------------------------------------

SILENT = "Nothing to add.\n<buddy_silent/>"


def _found(severity, title="T", **more):
    return f"A\n<buddy_finding>{json.dumps({'severity': severity, 'title': title, **more})}</buddy_finding>"


def _say(project, severity, key=None, kind="inspect", **more):
    finding = {"severity": severity, "title": severity, **({"issue_key": key} if key else {}), **more}
    return buddy.append_buddy_turn(project, "t1", {"kind": kind, "answer": "a", "proposals": [],
                                                   "finding": finding})["id"]


def _open(project):
    return [(f.get("issue_key"), f["severity"]) for f in buddy.open_findings(project, "t1")]


def _cursors(project):
    return [r for r in buddy._thread(project, "t1") if r["kind"] == "cursor"]


def _patrol(runner, project, lane="inspect", key="K"):
    signal = {"project": "p", "task": "t1", "lane": lane, "signal_keys": [key], "signals": []}
    return runner.patrol(project, "t1", "inspect", signal=signal)


def test_a_silent_turn_moves_the_cursor_and_the_next_one_resumes_it(setup):
    eng, _, _, project, fake, runner = setup
    first = runner.chat(project, "t1", "start")
    assert "<buddy_silent/>" not in fake.prompt()
    eng.checkpoint_task("t1", "M", author="human")
    fake.answer = SILENT
    assert _patrol(runner, project) == "silent"
    assert "<buddy_silent/>" in fake.prompt()
    assert [t["id"] for t in buddy.buddy_turns(project, "t1")] == [first["id"]]
    record, = _cursors(project)
    assert record["board_seq"] == buddy.board_cursor(project, "t1") == len(buddy._records(project, "t1"))
    assert record["session_id"] == first["session_id"] and record["signal_keys"] == ["K"]
    assert record["cost_usd"] == pytest.approx(0.01) and record["session_cost_usd"] == pytest.approx(0.02)
    fake.answer = "SPOKE"
    assert _patrol(runner, project) == "done"
    cmd = fake.calls[-1][0]
    assert cmd[cmd.index("--resume") + 1] == first["session_id"]
    assert buddy.buddy_turns(project, "t1")[-1]["cost_usd"] == pytest.approx(0.01)


def test_the_first_turn_may_be_silent_and_the_pipeline_says_so(setup):
    _, _, _, project, fake, _ = setup
    fake.answer = SILENT
    pipeline, clock = _timed(setup)
    clock[0] = 1180.0
    assert pipeline.process(_signal(project, "QUIET")) == "silent"
    assert buddy.buddy_turns(project, "t1") == [] and len(_cursors(project)) == 1 and _queue(project) == []
    assert PipelineState(project).read()["last_turn_at"]["t1"] == 1180.0
    events, _ = pipeline.bus.read("buddy.events", 0)
    assert events[-1].type == "turn.silent" and events[-1].data["signal_keys"] == ["QUIET"]


@pytest.mark.parametrize("what", ["finding", "actions", "doc_edits"])
def test_a_marker_beside_something_to_show_is_only_stripped(setup, what):
    eng, _, repo, project, fake, runner = setup
    task, mode = "t1", "inspect"
    block = {"finding": _found("warn")[2:], "doc_edits": "",
             "actions": '<buddy_actions>[{"type": "dispatch", "label": "l", "message": "m"}]</buddy_actions>'}[what]
    if what == "doc_edits":
        wt, task, mode = _worktree_task(eng, repo), "t2", "maintain_docs"
        subprocess.run(["git", "-C", wt, "init", "-q"], check=True)

        def run(cmd, cwd, env, timeout, cancel):
            (repo / ".worktrees" / "t2" / "docs" / "a.md").write_text("# new\n")
            return fake(cmd, cwd, env, timeout, cancel)

        runner.run = run
    for n, reply in enumerate((f"A\n<buddy_silent/>\n{block}", f"A\n{block}\n<buddy_silent/>")):
        fake.answer = reply
        if n and what == "doc_edits":
            (repo / ".worktrees" / "t2" / "docs" / "a.md").unlink()
        signal = {"project": "p", "task": task, "lane": "inspect", "signal_keys": ["K"], "signals": []}
        assert runner.patrol(project, task, mode, signal=signal) == "done"
        turn = buddy.buddy_turns(project, task)[-1]
        assert turn["answer"] == "A" and "silent" not in turn
        assert turn.get(what if what != "actions" else "proposals")


def test_a_marker_named_in_a_sentence_does_not_silence(setup):
    _, _, _, project, fake, runner = setup
    fake.answer = "The <buddy_silent/> marker is not handled."
    assert _patrol(runner, project) == "done"
    assert buddy.buddy_turns(project, "t1")[-1]["answer"] == fake.answer


def test_a_check_a_person_asked_for_has_no_silence(setup):
    _, _, _, project, fake, runner = setup
    _say(project, "warn", "k")
    assert runner.patrol(project, "t1", "inspect") == "done"
    assert "<buddy_silent/>" not in fake.prompt() and "<open_findings>" not in fake.prompt()


def test_findings_of_one_issue_are_one(setup):
    _, _, _, project, fake, runner = setup
    for severity in ("warn", "warn", "problem"):
        fake.answer = _found(severity, issue_key="slow-cache")
        assert _patrol(runner, project) == "done"
    assert _open(project) == [("slow-cache", "problem")]
    assert buddy.open_findings(project, "t1")[0]["turn_id"] == buddy.buddy_turns(project, "t1")[-1]["id"]
    assert '<open_findings>\n{"issue_key": "slow-cache", "severity": "warn"' in fake.prompt()
    _say(project, "warn", "other", supersedes=["no-such-key"])
    assert _open(project) == [("slow-cache", "problem"), ("other", "warn")]
    fake.answer = _found("resolved", issue_key="slow-cache", supersedes=["other"])
    assert _patrol(runner, project) == "done" and _open(project) == []


def test_findings_without_a_key_stay_apart_and_can_be_superseded_by_turn(setup):
    _, _, _, project, _, _ = setup
    old, other = _say(project, "warn"), _say(project, "warn")
    _say(project, "info")
    assert [f["turn_id"] for f in buddy.open_findings(project, "t1")] == [old, other]
    _say(project, "problem", "new", supersedes=[old])
    assert [f["turn_id"] for f in buddy.open_findings(project, "t1")][0] == other
    assert len(_open(project)) == 2


def test_a_dismissed_issue_reopens_only_when_it_gets_worse(setup):
    _, _, _, project, _, _ = setup
    buddy.dismiss_finding(project, "t1", _say(project, "warn", "k"))
    _say(project, "warn", "k")
    _say(project, "info", "k")
    _say(project, "warn", "k")
    assert _open(project) == []
    worse = _say(project, "problem", "k")
    assert _open(project) == [("k", "problem")]
    buddy.dismiss_finding(project, "t1", worse)
    _say(project, "warn", "k")
    _say(project, "problem", "k")
    assert _open(project) == []
    _say(project, "resolved", "k")
    _say(project, "warn", "k")
    assert _open(project) == [("k", "warn")]


@pytest.mark.parametrize("drop", ["info", "supersedes"])
def test_a_dismissed_level_outlives_a_reopening(setup, drop):
    _, _, _, project, _, _ = setup
    buddy.dismiss_finding(project, "t1", _say(project, "warn", "k"))
    _say(project, "problem", "k")
    _say(project, "warn", "k")  # the reopened one is still replaced by a lower restatement
    assert _open(project) == [("k", "warn")]
    if drop == "info":
        _say(project, "info", "k")
    else:
        _say(project, "info", supersedes=["k"])
    _say(project, "warn", "k")
    assert _open(project) == []
    _say(project, "problem", "k")
    assert _open(project) == [("k", "problem")]


def _looping(setup, form=None):
    eng, _, _, project, fake, runner = setup
    eng.add_items("t1", [{"key": "impl", "title": "impl", "role": "implementer", "goal": "g", "next": "done",
                          **({"form": form} if form else {})}], roles=_roles(), author="human")
    _item_in(eng, "t1", "later")
    fake.answer = _found("warn", issue_key="model-choice")
    assert _patrol(runner, project, lane="retry:impl") == "done"
    assert _open(project) == [("retry:impl", "warn")]
    pipeline = BuddyPipeline(runner, RulesBuddyGate())
    pipeline.scanner.baseline(project, "t1", startup=False)
    return eng, project, fake, pipeline


@pytest.mark.parametrize("end", ["done", "dropped"])
def test_a_passed_or_dropped_item_settles_its_retry_finding_without_a_turn(setup, end):
    eng, project, fake, pipeline = _looping(setup)
    pipeline.scan(project)
    assert _open(project) == [("retry:impl", "warn")]
    if end == "done":
        eng.report_item("t1", "impl", "ok", roles=_roles(), form=FORM)
    else:
        eng.drop_items("t1", ["impl"], "not needed", author="human")
    pipeline.scan(project)
    pipeline.scan(project)
    assert _open(project) == [] and len(fake.calls) == 1
    assert [r["issue_keys"] for r in buddy._thread(project, "t1") if r["kind"] == "resolve"] == [["retry:impl"]]
    assert len(buddy.buddy_turns(project, "t1")) == 1


@pytest.mark.parametrize("state", ["review", "blocked"])
def test_an_item_under_review_or_blocked_keeps_its_retry_finding(setup, state):
    review = {"fields": [{"name": "review", "type": "role", "role": "reviewer"}]}
    eng, project, _, pipeline = _looping(setup, review if state == "review" else None)
    if state == "review":
        eng.report_item("t1", "impl", "ok", roles=_roles(), form={})
        assert folded(buddy._task_of(project, "t1", buddy._records(project, "t1")))["impl"].get("delegating")
    else:
        eng.block_item("t1", "impl", "stuck", author="human")
    pipeline.scan(project)
    assert _open(project) == [("retry:impl", "warn")]


def test_server_flags():
    parser = server.build_parser()
    args = parser.parse_args([])
    assert not args.no_buddy and args.buddy_gate == "claude:haiku"
    assert parser.parse_args(["--no-buddy", "--buddy-gate", "rules"]).buddy_gate == "rules"
