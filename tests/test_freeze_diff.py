"""``freeze_diff`` (t112 part C3): the files a tester's diff changed are frozen for the item it serves and the
later writers of its container; the reviewer is given the tests too; a planner's answer to a guide request may
have the tester rewrite the tests (it resumes its own session and the freeze baseline moves with it)."""
import json
import subprocess

import pytest

from blast.agents import runner as agent_runner
from blast.agents.prompting import item_work
from blast.core import gittree
from blast.core.blackboard import ItemRejected
from blast.core.items import Item, RoleTraits, fold, item_state, items_of, why_idle
from blast.harness.handlers import Wake
from coding_roles import reconcile_idle
from blast.harness.hooks import item_owed
from fakes import FakeEmbedder, TEST_PROJECT, bound_engine

ROLES = {
    "implementer": RoleTraits(writes=True, yields_to=("explorer", "planner", "human")),
    "tester": RoleTraits(writes=True, freeze_diff=True), "reviewer": RoleTraits(), "human": RoleTraits(),
    "planner": RoleTraits(directs="planned"),
}
OK = {"tests": "ok"}


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path / "home"), embedder=FakeEmbedder())
    e.declare_task(None, title="Freeze", auto=True)
    return e


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    (d / "a.txt").write_text("0\n")
    return d


def t(e):
    return e.get_blackboard_state("t1")


def fit(e, key):
    return fold(t(e)["entries"] + t(e)["patches"])[key]


def impl(key="impl", **kw):
    return Item(key=key, title=f"do {key}", role="implementer", goal="cap at 10",
                constraints=("11th call raises",), **kw)


def run_tester_tdd(e, repo, files, sid="s-tester", exit_code=1, key="red"):
    base = gittree.tree(str(repo))
    run = e.start_run("t1", "tester", lambda *_: {"session_id": sid, "work": {"kind": "item"}, "base_tree": base},
                      timeout=60, item=key, cwd=str(repo))
    for name, text in files.items():
        (repo / name).write_text(text)
    ref = e.resolve_ref_path("refs/t1/impl_tdd.tests.json")
    ref.parent.mkdir(parents=True, exist_ok=True)
    ref.write_text(json.dumps({"cmd": "pytest", "exit_code": exit_code}))
    form = {"tests": "pytest: 1 failed\ntests: refs/t1/impl_tdd.tests.json", "red_reason": "cap is missing",
            "criteria": "clear"}
    rid = e.report_item("t1", key, "tests written", roles=ROLES, form=form)
    prev = (fold(t(e)["entries"] + t(e)["patches"])[key].get("rounds") or 1)
    git = {"files": [{"path": n} for n in files], "tree": gittree.tree(str(repo)), "base_tree": base,
           "diff_ref": f"refs/t1/impl_tdd.{prev}.diff", "added": 1, "deleted": 0}
    e.finish_run("t1", run["id"], "ok", session_id=sid, data={"git": git})
    return rid


def impl_run(e, repo, sid="s-impl"):
    base = gittree.tree(str(repo))
    return e.start_run("t1", "implementer", lambda *_: {"session_id": sid, "work": {"kind": "item"}, "base_tree": base},
                       timeout=60, item="impl", cwd=str(repo))


def wakes(e):
    return [r for r in t(e)["entries"] if r.get("action") == "ITEM" and r.get("why")]


def setup(engine, repo):
    from tests.test_tester import plan
    plan(engine)
    run_tester_tdd(engine, repo, {"test_cap.py": "def test_cap():\n    assert False\n"})
    return impl_run(engine, repo)


# -- the freeze -------------------------------------------------------------------------------

def test_the_implementer_cannot_report_over_a_frozen_file_and_no_planner_is_woken(engine, repo):
    run = setup(engine, repo)
    agent = {"run_id": run["id"], "item": "impl"}
    (repo / "test_cap.py").write_text("def test_cap():\n    assert True\n")
    (repo / "cap.py").write_text("LIMIT = 10\n")  # its own file is fine
    n = len(wakes(engine))
    with pytest.raises(ItemRejected, match=r"froze \(red: test_cap\.py\).*yield.*planner"):
        engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run=agent)
    assert item_state(t(engine), "impl") != "done" and len(wakes(engine)) == n
    (repo / "test_cap.py").write_text("def test_cap():\n    assert False\n")  # restored: only its own work is left
    engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run=agent)
    assert any(r["action"] == "REPORT" and r["item"] == "impl" for r in t(engine)["entries"])
    assert len(wakes(engine)) == n


def test_the_cli_refuses_with_exit_code_3(engine, repo, tmp_path, monkeypatch, capsys):
    from blast.cli import main
    run = setup(engine, repo)
    (repo / "test_cap.py").write_text("changed\n")
    for k, v in {"BLAST_HOME": str(tmp_path / "home"), "BLAST_TASK": "t1", "BLAST_ITEM": "impl",
                 "BLAST_RUN_ID": run["id"], "BLAST_PROJECT": TEST_PROJECT}.items():
        monkeypatch.setenv(k, v)
    try:
        code = main(["bb", "report", "--summary", "done", "--field", "tests=ok"])
    except SystemExit as e:
        code = e.code
    assert code == 3 and "froze" in capsys.readouterr().err


def test_a_follow_up_report_is_held_to_the_freeze_too(engine, repo):
    run = setup(engine, repo)
    engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run={"run_id": run["id"], "item": "impl"})
    engine.finish_run("t1", run["id"], "ok")
    engine.reply_task("t1", "why this way?", author="human", item="impl")
    (repo / "test_cap.py").write_text("changed\n")
    with pytest.raises(ItemRejected, match="froze"):
        engine.report_item("t1", "impl", "again", roles=ROLES, form=OK)


def test_the_stop_hook_gives_the_same_hint(engine, repo):
    setup(engine, repo)
    assert "froze" not in item_owed(t(engine), "t1", "impl", roles=ROLES)
    (repo / "test_cap.py").write_text("changed\n")
    owed = item_owed(t(engine), "t1", "impl", roles=ROLES)
    assert "test_cap.py" in owed and "yield" in owed and "planner" in owed


def test_the_freeze_covers_the_later_writers_of_the_container_not_the_tester(engine, repo):
    from blast.core.delegation import frozen_for
    engine.add_items("t1", [Item(key="feat", title="feat", role=None)], roles=ROLES)
    engine.add_items("t1", [impl("feat/a", parent="feat", next="feat/b"),
                            impl("feat/b", parent="feat", staged=True, next="done")], roles=ROLES)
    items = {k: dict(v) for k, v in fold(t(engine)["entries"] + t(engine)["patches"]).items()}
    items["feat/tdd"] = {"key": "feat/tdd", "role": "tester", "result": "t1#9", "parent": "feat", "by": "feat/a"}
    entries = [{"action": "AGENT_STARTED", "id": "t1#r", "item": "feat/tdd"},
               {"action": "AGENT_FINISHED", "started": "t1#r", "item": "feat/tdd", "outcome": "ok",
                "data": {"git": {"files": [{"path": "test_x.py"}], "tree": "abc", "diff_ref": "r"}}}]
    assert [f[0] for f in frozen_for(items, entries, "feat/a", ROLES)] == ["feat/tdd"]  # the item it serves
    assert [f[0] for f in frozen_for(items, entries, "feat/b", ROLES)] == ["feat/tdd"]  # a later writer
    assert frozen_for(items, entries, "feat/tdd", ROLES) == []  # a freeze item is not frozen by itself
    assert frozen_for(items, entries, "feat", ROLES) == []


# -- the reviewer sees the tests ----------------------------------------------------------------

def test_the_review_delegate_is_given_the_testers_diff_and_report(engine, repo, legacy_coding_fleet):
    engine.pin_task_fleet("t1", legacy_coding_fleet)
    engine.add_items("t1", [impl(next="done", form={"tdd": "tester"})], roles=ROLES)
    run_tester_tdd(engine, repo, {"test_cap.py": "assert False"}, key="impl/tdd")
    run = impl_run(engine, repo)
    work = item_work(items_of(t(engine)["entries"])["impl"], t(engine), templates=legacy_coding_fleet.templates())
    assert work["input_form"]["values"]["tdd"]["item"] == "impl/tdd"
    assert "tdd" not in work["output_form"]["values"]
    (repo / "cap.py").write_text("LIMIT = 10\n")
    engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run={"run_id": run["id"], "item": "impl"})
    engine.finish_run("t1", run["id"], "ok", data={"git": {
        "files": [{"path": "cap.py"}], "tree": gittree.tree(str(repo)), "diff_ref": "refs/t1/impl.diff",
        "added": 1, "deleted": 0}})
    review = items_of(t(engine)["entries"])["impl/review"]
    work = item_work(review, t(engine))
    after = {a["item"]: a for a in work["after"]}
    assert "impl/tdd" in after and after["impl/tdd"]["git"]["files"] == ["test_cap.py"]
    assert after["impl/tdd"]["git"]["diff_ref"] and after["impl/tdd"]["summary"]["title"] == "tests written"
    assert after["impl"]["git"]["files"] == ["cap.py"]  # the implementer's own diff has no tests


# -- rewriting the tests ----------------------------------------------------------------------

def ask_guide(engine, run):
    engine.yield_items("t1", "impl", [Item(key="impl/design", title="the tests look wrong", role="planner")],
                       roles=ROLES, author="claude-implementer", summary="needs a direction",
                       agent_run={"run_id": run["id"], "item": "impl"})
    engine.finish_run("t1", run["id"], "ok", session_id="s-impl")


def planner_answers(engine, **kw):
    engine.wake_director("t1", "planner", {"kind": "guidance", "basis_id": "g"})
    run = engine.start_run("t1", "planner", lambda *_: {"session_id": "p"}, timeout=60, item=wakes(engine)[-1]["key"])
    engine.report_item("t1", wakes(engine)[-1]["key"], "criteria revised", roles=ROLES, answer=["impl/design"],
                       agent_run={"run_id": run["id"], "item": wakes(engine)[-1]["key"]}, **kw)
    engine.finish_run("t1", run["id"], "ok")


def test_a_retest_reopens_the_same_tester_in_its_session_and_the_baseline_moves(engine, repo, tmp_path):
    run = setup(engine, repo)
    engine.wake_director("t1", "planner", {"kind": "start", "basis_id": "x"})
    ask_guide(engine, run)
    planner_answers(engine, retest=["red"])
    helper = fit(engine, "red")
    assert helper["handoff"] and item_state(t(engine), "red") == "ready"
    assert item_state(t(engine), "impl") == "waiting"  # the implementer waits for the rewritten tests
    assert sorted(items_of(t(engine)["entries"])) == ["impl", "impl/design", "plan", "planner@1", "red"]  # the same item, no tdd2
    seen = []

    def command(ctx):
        seen.append((ctx.session_id, ctx.resume))
        return ["true"]

    from blast.agents.runner import RoleSpec, RunAssignment
    work = item_work(items_of(t(engine)["entries"])["red"], t(engine))
    agent_runner.run(tmp_path / "home", TEST_PROJECT, RunAssignment(task="t1", cwd=str(repo), work=work, item="red"),
                     RoleSpec(name="tester", author="claude-tester", command=command, timeout=60, freeze_diff=True),
                     popen=lambda *a, **kw: subprocess.Popen(["echo", "{}"], **kw))
    assert seen == [("s-tester", True)]  # the tester's own session, resumed
    # the rewritten tests: round 2 (the runner records the accumulated files); the new baseline is the new tree
    run2 = engine.start_run("t1", "tester", lambda *_: {"session_id": "s-tester", "work": {"kind": "item", "handoff": []},
                                                          "base_tree": gittree.tree(str(repo))},
                            timeout=60, item="red", cwd=str(repo))
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")
    (repo / "test_more.py").write_text("def test_more():\n    assert False\n")
    form = {"tests": "pytest: 2 failed\ntests: refs/t1/impl_tdd.tests.json", "red_reason": "still missing",
            "criteria": "clear"}
    engine.report_item("t1", "red", "tests rewritten", roles=ROLES, form=form)
    engine.finish_run("t1", run2["id"], "ok", session_id="s-tester", data={"git": {
        "files": [{"path": "test_cap.py"}, {"path": "test_more.py"}], "tree": gittree.tree(str(repo)),
        "diff_ref": "refs/t1/impl_tdd.2.diff", "added": 2, "deleted": 0}})
    assert item_state(t(engine), "impl") == "ready"  # the implementer resumes
    run3 = impl_run(engine, repo)
    engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run={"run_id": run3["id"], "item": "impl"})  # new baseline holds
    assert item_state(t(engine), "impl") == "done"


def test_the_new_baseline_freezes_the_rewritten_files(engine, repo):
    run = setup(engine, repo)
    engine.wake_director("t1", "planner", {"kind": "start", "basis_id": "x"})
    ask_guide(engine, run)
    planner_answers(engine, retest=["red"])
    run2 = engine.start_run("t1", "tester", lambda *_: {"session_id": "s-tester", "work": {"kind": "item"},
                                                          "base_tree": gittree.tree(str(repo))},
                            timeout=60, item="red", cwd=str(repo))
    (repo / "test_more.py").write_text("def test_more():\n    assert False\n")
    form = {"tests": "pytest: 2 failed\ntests: refs/t1/impl_tdd.tests.json", "red_reason": "still missing",
            "criteria": "clear"}
    engine.report_item("t1", "red", "tests rewritten", roles=ROLES, form=form)
    engine.finish_run("t1", run2["id"], "ok", data={"git": {
        "files": [{"path": "test_cap.py"}, {"path": "test_more.py"}], "tree": gittree.tree(str(repo)),
        "diff_ref": "refs/t1/impl_tdd.2.diff", "added": 2, "deleted": 0}})
    run3 = impl_run(engine, repo)
    (repo / "test_more.py").write_text("changed\n")
    with pytest.raises(ItemRejected, match=r"froze.*test_more\.py"):
        engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run={"run_id": run3["id"], "item": "impl"})


def test_a_retest_needs_a_guide_answer_and_a_settled_freeze_delegate(engine, repo):
    run = setup(engine, repo)
    engine.wake_director("t1", "planner", {"kind": "start", "basis_id": "x"})
    ask_guide(engine, run)
    with pytest.raises(ItemRejected, match="nothing to retest"):
        planner_answers(engine, retest=["nope"])
    with pytest.raises(ItemRejected, match="goes with --answer"):
        engine.report_item("t1", wakes(engine)[-1]["key"], "x", roles=ROLES, retest=["red"], items=[])



# -- an approved test change (director's --unfreeze) ---------------------------------------------
# The writer asks the planner about its frozen tests (a guide request), and the planner answers with
# --answer and --unfreeze. The approval moves the freeze baseline of those paths only: the writer's and the
# later writers' reports then pass, and a new edit is refused again.

def guide_on(engine, key, run, *, finish=True):
    engine.wake_director("t1", "planner", {"kind": "start", "basis_id": "x"})
    engine.yield_items("t1", key, [Item(key=f"{key}/design", title="the tests look wrong", role="planner")],
                       roles=ROLES, author="claude-implementer", summary="needs a direction",
                       agent_run={"run_id": run["id"], "item": key})
    if finish:
        engine.finish_run("t1", run["id"], "ok", session_id="s-impl")


def planner_approves(engine, paths, key="impl"):
    engine.wake_director("t1", "planner", {"kind": "guidance", "basis_id": "g"})
    wake = wakes(engine)[-1]["key"]
    run = engine.start_run("t1", "planner", lambda *_: {"session_id": "p"}, timeout=60, item=wake)
    engine.report_item("t1", wake, "approved the test change", roles=ROLES, answer=[f"{key}/design"],
                       unfreeze=list(paths), agent_run={"run_id": run["id"], "item": wake})
    engine.finish_run("t1", run["id"], "ok")


def test_an_approved_test_change_lets_the_writer_report(engine, repo):
    run = setup(engine, repo)
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")
    guide_on(engine, "impl", run)
    planner_approves(engine, ["test_cap.py"])
    run2 = impl_run(engine, repo)
    (repo / "cap.py").write_text("LIMIT = 10\n")
    engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run={"run_id": run2["id"], "item": "impl"})
    assert item_state(t(engine), "impl") == "done"


def test_an_approved_test_stays_frozen_against_a_new_edit(engine, repo):
    run = setup(engine, repo)
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")
    guide_on(engine, "impl", run)
    planner_approves(engine, ["test_cap.py"])
    run2 = impl_run(engine, repo)
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 3\n")
    with pytest.raises(ItemRejected, match=r"froze.*test_cap\.py"):
        engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run={"run_id": run2["id"], "item": "impl"})
    assert item_state(t(engine), "impl") != "done"


@pytest.mark.parametrize("case", ["outside-freeze", "writer-not-director", "no-answer", "writer-running"])
def test_a_refused_unfreeze_writes_no_record(engine, repo, case):
    run = setup(engine, repo)
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")
    (repo / "cap.py").write_text("LIMIT = 10\n")
    guide_on(engine, "impl", run, finish=case != "writer-running")
    engine.wake_director("t1", "planner", {"kind": "guidance", "basis_id": "g"})
    wake = wakes(engine)[-1]["key"]
    planner = engine.start_run("t1", "planner", lambda *_: {"session_id": "p"}, timeout=60, item=wake)
    before = (len(t(engine)["entries"]), item_state(t(engine), "impl"))
    with pytest.raises(ItemRejected):
        if case == "writer-not-director":
            engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, unfreeze=["test_cap.py"],
                               agent_run={"run_id": run["id"], "item": "impl"})
        elif case == "no-answer":
            engine.report_item("t1", wake, "approved", roles=ROLES, items=[], unfreeze=["test_cap.py"],
                               agent_run={"run_id": planner["id"], "item": wake})
        else:
            engine.report_item("t1", wake, "approved", roles=ROLES, answer=["impl/design"],
                               unfreeze=["cap.py" if case == "outside-freeze" else "test_cap.py"],
                               agent_run={"run_id": planner["id"], "item": wake})
    assert (len(t(engine)["entries"]), item_state(t(engine), "impl")) == before  # no record was written


def test_the_other_frozen_paths_of_the_same_freeze_item_stay_frozen(engine, repo):
    from tests.test_tester import plan
    plan(engine)
    run_tester_tdd(engine, repo, {"test_cap.py": "def test_cap():\n    assert False\n",
                                  "test_more.py": "def test_more():\n    assert False\n"})
    run = impl_run(engine, repo)
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")
    (repo / "test_more.py").write_text("def test_more():\n    assert 1 == 2\n")
    guide_on(engine, "impl", run)
    planner_approves(engine, ["test_cap.py"])
    run2 = impl_run(engine, repo)
    with pytest.raises(ItemRejected, match=r"froze.*test_more\.py") as info:
        engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run={"run_id": run2["id"], "item": "impl"})
    assert "test_cap.py" not in str(info.value)  # the approved file is no longer frozen


def test_a_later_writer_of_the_container_starts_from_the_new_baseline(engine, repo, legacy_coding_fleet):
    engine.pin_task_fleet("t1", legacy_coding_fleet)
    engine.add_items("t1", [Item(key="feat", title="feat", role=None)], roles=ROLES)
    engine.add_items("t1", [impl("feat/a", parent="feat", next="feat/b", form={"tdd": "tester", "review": None}),
                            impl("feat/b", parent="feat", staged=True, next="done", form={"review": None})],
                     roles=ROLES)
    tdd = next(k for k in items_of(t(engine)["entries"]) if k.endswith("/tdd"))
    run_tester_tdd(engine, repo, {"test_cap.py": "def test_cap():\n    assert False\n"}, key=tdd)

    def start(key):
        return engine.start_run("t1", "implementer", lambda *_: {"base_tree": gittree.tree(str(repo))},
                                timeout=60, item=key, cwd=str(repo))

    run = start("feat/a")
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")
    guide_on(engine, "feat/a", run)
    planner_approves(engine, ["test_cap.py"], key="feat/a")
    run2 = start("feat/a")
    (repo / "cap.py").write_text("LIMIT = 10\n")
    engine.report_item("t1", "feat/a", "done", roles=ROLES, form=OK, agent_run={"run_id": run2["id"], "item": "feat/a"})
    run3 = start("feat/b")
    (repo / "b.py").write_text("B = 1\n")
    engine.report_item("t1", "feat/b", "done", roles=ROLES, form=OK, agent_run={"run_id": run3["id"], "item": "feat/b"})
    assert item_state(t(engine), "feat/b") == "done"  # the approved file is not frozen for the later writer


def test_a_tester_rerun_after_the_approval_voids_it(engine, repo):
    run = setup(engine, repo)
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")
    guide_on(engine, "impl", run)
    planner_approves(engine, ["test_cap.py"])
    run_tester_tdd(engine, repo, {"test_cap.py": "def test_cap():\n    assert 'v3'\n"}, key="red")
    run2 = impl_run(engine, repo)
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")  # the approved version, again
    with pytest.raises(ItemRejected, match=r"froze.*test_cap\.py"):
        engine.report_item("t1", "impl", "done", roles=ROLES, form=OK, agent_run={"run_id": run2["id"], "item": "impl"})


# -- frozen retry guard (t199): plain retry of a frozen-blocked writer must be refused ----------

def _block_impl_frozen(engine, repo):
    """Set up: implementer started, frozen file changed, run ended, item blocked.
    Returns the run."""
    run = setup(engine, repo)
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")
    engine.finish_run("t1", run["id"], "ok", session_id="s-impl")
    engine.block_item("t1", "impl", "changed a frozen file", author="agent")
    return run


def test_plain_retry_of_a_frozen_blocked_writer_is_refused(engine, repo):
    """A plain retry_item (no unfreeze) on a writer blocked due to frozen paths raises ItemRejected
    mentioning --unfreeze, and does NOT clear the block or enable a new run."""
    _block_impl_frozen(engine, repo)
    assert item_state(t(engine), "impl") == "blocked"
    n_entries = len(t(engine)["entries"])
    with pytest.raises(ItemRejected, match=r"unfreeze"):
        engine.retry_item("t1", "impl", author="human", human=True, prompt="please fix")
    # block must still be set and no new RETRY record was written
    assert item_state(t(engine), "impl") == "blocked"
    assert len(t(engine)["entries"]) == n_entries


def test_plain_retry_of_a_frozen_blocked_writer_is_refused_no_prompt(engine, repo):
    """Same refusal without prompt (the agent-issued plain retry path)."""
    _block_impl_frozen(engine, repo)
    with pytest.raises(ItemRejected, match=r"unfreeze"):
        engine.retry_item("t1", "impl")
    assert item_state(t(engine), "impl") == "blocked"


def test_unfreeze_retry_via_report_item_still_proceeds(engine, repo):
    """A director's REPORT with --retry and --unfreeze is the legitimate unfreeze path.
    It goes through report_item/_check_unfreeze, NOT through retry_item, so it is unaffected."""
    run = setup(engine, repo)
    (repo / "test_cap.py").write_text("def test_cap():\n    assert 1 == 2\n")
    # guide request so the planner has an answer to give (--unfreeze requires --answer or --retry)
    guide_on(engine, "impl", run)
    # planner approves via report_item with --answer + --unfreeze (this is NOT retry_item)
    planner_approves(engine, ["test_cap.py"])
    # impl is now ready (the unfreeze-answer resumed it), not blocked
    assert item_state(t(engine), "impl") == "ready"


def test_non_frozen_blocked_retry_is_unaffected(engine, repo):
    """A plain retry of a writer blocked for a non-freeze reason must proceed normally."""
    from tests.test_tester import plan
    plan(engine)
    run_tester_tdd(engine, repo, {"test_cap.py": "def test_cap():\n    assert False\n"})
    run = impl_run(engine, repo)
    # block impl for an unrelated reason (no frozen file changed)
    engine.finish_run("t1", run["id"], "ok", session_id="s-impl")
    engine.block_item("t1", "impl", "unrelated problem", author="agent")
    assert item_state(t(engine), "impl") == "blocked"
    # plain retry must NOT be refused — the item is not frozen-blocked
    engine.retry_item("t1", "impl", author="human", human=True, prompt="fixed")
    assert item_state(t(engine), "impl") != "blocked"
