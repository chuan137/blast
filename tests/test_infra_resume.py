"""A continuation run (a yield return, a handoff bounce, a person's reply) that fails for an
infrastructure reason (billing_error, abandoned) is retried as that continuation: the item's own
session, the same return in its prompt, and no attempt. An agent's own failure keeps the existing rules.

Driven through the engine's write paths (claim, yield, report, finish) and read through the public
helpers the prompt and the admit gates use: ``folded``, ``yield_return``, ``handoff_return``,
``open_reply``, ``item_work``, ``last_session``, ``attempts_for_item``."""
import subprocess
import uuid

import pytest

from blast.agents.prompting import item_work
from blast.agents.runs import last_session
from blast.core import gittree
from blast.core.common import AGENT_STARTED
from blast.core.items import (
    Item, RoleTraits, folded, handoff_return, items_of, open_reply, yield_return,
)
from blast.harness.runs import attempts_for_item
from fakes import FakeEmbedder, bound_engine

TID = "t1"
CWD = "/repo/work"
ROLES = {"explorer": RoleTraits(), "implementer": RoleTraits(writes=True), "reviewer": RoleTraits(),
         "human": RoleTraits()}
IMPL_FORM = {"fields": [{"name": "tests", "required": True},
                        {"name": "review", "type": "role", "role": "reviewer", "when": "has_diff", "max_rounds": 3}]}
BILLING = {"billing_error": True}


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path / "home"), embedder=FakeEmbedder())
    e.declare_task(None, title="Resume", auto=True)
    return e


def _state(e):
    return e.get_blackboard_state(TID)


def _run(e, key, *, outcome="ok", data=None, session="s-1", cwd=CWD, edit=None, form=None, resumed=False):
    """One run of item ``key``, started the way the runner starts it. A continuation (a yield return, a
    handoff, a reply) carries its markers in AGENT_STARTED ``work`` and resumes the item's own session when
    ``last_session`` finds one; any other run starts ``session``. ``edit`` writes the tree and ``form`` reports
    before the run finishes with ``outcome``."""
    t = _state(e)
    item = items_of(t["entries"])[key]
    work = item_work(item, t)
    marks = {"kind": "item"}
    if work.get("yielded") is not None:
        marks["yielded"] = sorted(work["yielded"])
    if work.get("handoff") is not None:
        marks["handoff"] = sorted(work["handoff"])
    if work.get("reply"):
        marks["reply"] = work["reply"]["reply"]
    if len(marks) > 1:
        prev = last_session(t["entries"], item.role, cwd, item=key, failed=True)
        sid = prev[0] if prev else str(uuid.uuid4())
    else:
        sid = session
    base = gittree.tree(cwd)
    fields = {"pid": None, "session_id": sid, "resumed": resumed, "work": marks, **({"base_tree": base} if base else {})}
    started = e.claim_run(TID, item.role, lambda *_: fields, timeout=60, validate=lambda _t: True,
                          item=key, cwd=cwd)
    if edit is not None:
        edit()
    if form is not None:
        e.report_item(TID, key, f"{key} done", roles=ROLES, form=form)
    e.finish_run(TID, started["id"], outcome, session_id=sid, data=data)
    return started


def _last_start(e, key):
    return [r for r in _state(e)["entries"] if r.get("action") == AGENT_STARTED and r.get("item") == key][-1]


def _yielded(e, key="work", child="c", session="s-1"):
    """Item ``key`` yields one child in its first run (ok), and the child reports: a return is owed."""
    e.add_items(TID, [Item(key=key, title=key, role="explorer")], roles=ROLES)
    started = e.claim_run(TID, "explorer", lambda *_: {"pid": None, "session_id": session}, timeout=60,
                          validate=lambda _t: True, item=key, cwd=CWD)
    e.yield_items(TID, key, [{"key": child, "title": child, "role": "explorer"}], roles=ROLES,
                  author="claude-explorer")
    e.finish_run(TID, started["id"], "ok", session_id=session)
    e.report_item(TID, child, "found it", roles=ROLES, form={"findings": "Found it."})


# -- a yield return ----------------------------------------------------------------------


@pytest.mark.parametrize("outcome,data", [("error", BILLING), ("abandoned", None)],
                         ids=["billing_error", "abandoned"])
def test_a_yield_resume_hit_by_an_infra_failure_keeps_its_return_session_and_no_attempt(engine, outcome, data):
    _yielded(engine)
    owed = yield_return(_state(engine), "work")
    assert set(owed) == {"c"}
    before = folded(_state(engine))["work"]["attempts"]

    _run(engine, "work", outcome=outcome, data=data)  # the resume fails on infrastructure

    t = _state(engine)
    assert yield_return(t, "work") == owed  # the return is still owed to the retry
    assert "c" in item_work(items_of(t["entries"])["work"], t)["yielded"]  # and the retry's prompt has it
    assert last_session(t["entries"], "explorer", CWD, item="work", failed=True)[0] == "s-1"
    assert folded(t)["work"]["attempts"] == before  # no attempt burned
    assert attempts_for_item(t["entries"], "work") == folded(t)["work"]["attempts"]

    _run(engine, "work")  # the retry
    start = _last_start(engine, "work")
    assert start["session_id"] == "s-1"  # resumes the item's own session
    assert start["work"]["yielded"] == ["c"]  # AGENT_STARTED records the resume of the yield


def test_a_yield_resume_hit_by_an_agent_error_does_not_keep_its_return(engine):
    _yielded(engine)
    _run(engine, "work", outcome="error")  # the agent's own failure: no infrastructure reason
    assert yield_return(_state(engine), "work") is None


def test_a_yield_resume_without_a_session_still_hands_the_return_to_the_retry(engine):
    _yielded(engine, session=None)  # the item stored no session to resume
    owed = yield_return(_state(engine), "work")
    assert set(owed) == {"c"}

    _run(engine, "work", outcome="error", data=BILLING)

    t = _state(engine)
    assert yield_return(t, "work") is not None  # a fresh session is still given the return
    assert "c" in item_work(items_of(t["entries"])["work"], t)["yielded"]


# -- a handoff bounce ---------------------------------------------------------------------


def test_a_handoff_resume_hit_by_an_infra_failure_keeps_its_bounce_and_no_attempt(tmp_path, engine):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "a.txt").write_text("0\n")
    cwd = str(repo)
    engine.add_items(TID, [Item(key="impl", title="impl", role="implementer", form=IMPL_FORM, next="done")],
                     roles=ROLES)
    _run(engine, "impl", cwd=cwd, form={"tests": "ok"},
         edit=lambda: (repo / "a.txt").write_text("1\n"))  # the review delegate opens
    _run(engine, "impl/review", cwd=cwd, form={"verdict": "fail", "findings": "bug"})  # bounces back to impl
    owed = handoff_return(_state(engine), "impl")
    assert owed is not None and set(owed) == {"impl/review"}
    before = folded(_state(engine))["impl"]["attempts"]

    _run(engine, "impl", cwd=cwd, outcome="error", data=BILLING, session="s-impl")  # infrastructure failure

    t = _state(engine)
    assert handoff_return(t, "impl") == owed
    assert "impl/review" in item_work(items_of(t["entries"])["impl"], t)["handoff"]
    assert folded(t)["impl"]["attempts"] == before

    _run(engine, "impl", cwd=cwd)  # the retry
    assert _last_start(engine, "impl")["work"]["handoff"] == ["impl/review"]


# -- a session that could not be resumed -----------------------------------------------------


LOST = {"subtype": "resume_failed"}


@pytest.mark.parametrize("resumed", [True, False])
def test_a_lost_session_gives_a_yield_return_back_only_to_a_run_that_did_resume(engine, resumed):
    _yielded(engine)
    owed = yield_return(_state(engine), "work")

    _run(engine, "work", outcome="error", data=LOST, resumed=resumed)

    t = _state(engine)
    assert yield_return(t, "work") == (owed if resumed else None)
    assert ("c" in (item_work(items_of(t["entries"])["work"], t)["yielded"] or {})) is resumed


def test_a_lost_session_keeps_a_handoff_for_the_rebuilt_run(tmp_path, engine):
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    (repo / "a.txt").write_text("0\n")
    cwd = str(repo)
    engine.add_items(TID, [Item(key="impl", title="impl", role="implementer", form=IMPL_FORM, next="done")],
                     roles=ROLES)
    _run(engine, "impl", cwd=cwd, form={"tests": "ok"}, edit=lambda: (repo / "a.txt").write_text("1\n"))
    _run(engine, "impl/review", cwd=cwd, form={"verdict": "fail", "findings": "bug"})
    owed = handoff_return(_state(engine), "impl")

    _run(engine, "impl", cwd=cwd, outcome="error", data=LOST, resumed=True)

    t = _state(engine)
    assert owed is not None and handoff_return(t, "impl") == owed
    assert item_work(items_of(t["entries"])["impl"], t)["handoff"]["impl/review"]["form"]["findings"] == "bug"


# -- a person's reply ----------------------------------------------------------------------


def test_a_reply_turn_hit_by_an_infra_failure_is_still_the_reply_turn(engine):
    engine.add_items(TID, [Item(key="work", title="work", role="explorer")], roles=ROLES)
    engine.block_item(TID, "work", "stuck")
    reply = engine.reply_task(TID, "try the other way", item="work", author="human")
    _run(engine, "work", outcome="error", data=BILLING)  # the reply's turn fails on infrastructure

    t = _state(engine)
    assert open_reply(t, "work")["reply"] == reply
    assert open_reply(t, "work", pending_only=True) is not None  # the retry is the reply's turn again
    assert item_work(items_of(t["entries"])["work"], t)["reply"]["reply"] == reply


# -- runs that are not continuations ----------------------------------------------------


def test_a_plain_run_hit_by_a_billing_error_retries_with_no_return_and_no_attempt(engine):
    engine.add_items(TID, [Item(key="work", title="work", role="explorer")], roles=ROLES)
    _run(engine, "work", outcome="error", data=BILLING)
    t = _state(engine)
    assert yield_return(t, "work") is None and handoff_return(t, "work") is None
    assert folded(t)["work"]["attempts"] == 0
    assert attempts_for_item(t["entries"], "work") == 0


def test_a_plain_run_failing_by_the_agent_burns_its_attempt(engine):
    engine.add_items(TID, [Item(key="work", title="work", role="explorer")], roles=ROLES)
    _run(engine, "work", outcome="error")
    t = _state(engine)
    assert folded(t)["work"]["attempts"] == 1
    assert attempts_for_item(t["entries"], "work") == 1
