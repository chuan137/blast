"""``type: role`` form fields (docs/design/form-role-fields.md §3.1-§3.3; §6 cases 1-4, 5, 9)."""
import subprocess

import pytest

from blast.agents import runner as agent_runner
from blast.agents.prompting import _yield_info, form_output_lines, item_work, worker_prompt
from blast.agents.runner import RoleSpec, RunAssignment
from blast.core import gittree
from blast.core.errors import TaskClosedError
from blast.core.forms import Field, FormRejected, validate_form
from blast.core.items import (
    Item, ItemRejected, Replay, RoleTraits, board, fold, handoff_return, idle, item_state, items_of,
    why_idle,
)
from blast.harness.handlers import Wake
from coding_roles import reconcile_idle, reconcile_stops
from fakes import TEST_PROJECT, FakeEmbedder, bound_engine

pytestmark = pytest.mark.usefixtures("reuse_coding_fleet")


ROLES = {"implementer": RoleTraits(writes=True), "reviewer": RoleTraits(), "human": RoleTraits(),
         "planner": RoleTraits(directs="planned")}
REVIEW = {"name": "review", "type": "role", "role": "reviewer", "when": "has_diff", "max_rounds": 3}
IMPL = {"fields": [{"name": "tests", "required": True}, REVIEW]}
FAIL = {"verdict": "fail", "findings": "bug"}
PASS = {"verdict": "pass", "findings": "ok"}


@pytest.fixture
def engine(tmp_path):
    e = bound_engine(str(tmp_path / "home"), embedder=FakeEmbedder())
    e.declare_task(None, title="Roles", auto=True)
    return e


@pytest.fixture
def repo(tmp_path):
    d = tmp_path / "repo"
    d.mkdir()
    subprocess.run(["git", "init", "-q"], cwd=d, check=True)
    (d / "a.txt").write_text("0\n")
    return d


def impl(key, **kw):
    return Item(key=key, title=f"do {key}", role="implementer", form=dict(IMPL), **kw)


def t(e):
    return e.get_blackboard_state("t1")


def fit(e, key):
    return fold(t(e)["entries"] + t(e)["patches"])[key]


def wakes(e):
    """Whether the harness would wake the planner now, as the scheduler asks."""
    if idle(t(e)):
        return isinstance(reconcile_idle(t(e)), Wake)
    return reconcile_stops(t(e)) is not None


def add(e, *items):
    e.add_items("t1", list(items), roles=ROLES)


class Run:
    """One agent run of an item: started with the tree as the runner records it, then reported."""

    def __init__(self, e, key, cwd):
        self.e, self.key = e, key
        role = items_of(t(e)["entries"])[key].role
        work = {"kind": "item"}
        if handoff_return(t(e), key) is not None:
            work["handoff"] = sorted(handoff_return(t(e), key))
        base = gittree.tree(str(cwd))
        self.run = e.start_run("t1", role, lambda *_: {"session_id": f"s-{key}", "work": work,
                                                       **({"base_tree": base} if base else {})},
                               timeout=60, item=key, cwd=str(cwd))

    def report(self, form):
        eid = self.e.report_item("t1", self.key, f"{self.key} done", roles=ROLES, form=form)
        self.e.finish_run("t1", self.run["id"], "ok")
        return eid


def change(e, key, repo, text):
    run = Run(e, key, repo)
    (repo / "a.txt").write_text(text)
    return run.report({"tests": "ok"})


def review(e, key, repo, form):
    return Run(e, key, repo).report(dict(form))


def test_a_pass_backfills_the_field_and_routes_in_one_run(engine, repo):
    add(engine, impl("impl", next="down"), impl("down", staged=True, next="done"))
    change(engine, "impl", repo, "1\n")
    assert item_state(t(engine), "impl") == "waiting" and fit(engine, "down")["state"] == "staged"
    helper = items_of(t(engine)["entries"])["impl/review"]
    assert (helper.role, helper.parent, helper.by) == ("reviewer", "impl", "impl")
    assert item_state(t(engine), "impl/review") == "ready"
    work = item_work(helper, t(engine))
    assert [a["item"] for a in work["after"]] == ["impl"] and work["after"][0]["form"]["tests"] == "ok"
    rid = review(engine, "impl/review", repo, PASS)
    done = fit(engine, "impl")
    assert item_state(t(engine), "impl") == "done" and done["attempts"] == 1 and done["turns"] == 1
    assert done["form_values"]["review"] == {"role": "reviewer", "item": "impl/review", "report": rid,
                                             "tree": gittree.tree(str(repo)), "verdict": "pass"}
    assert fit(engine, "down")["state"] == "open" and done["next_chosen"] == ["down"]


def test_a_fail_resumes_both_sides_without_waking_the_planner(engine, repo):
    add(engine, impl("impl", next="done"))
    change(engine, "impl", repo, "1\n")
    first = review(engine, "impl/review", repo, FAIL)
    assert item_state(t(engine), "impl") == "ready" and fit(engine, "impl")["handoff"] == first
    assert handoff_return(t(engine), "impl")["impl/review"]["form"]["findings"] == "bug"
    assert not wakes(engine)
    served = item_work(items_of(t(engine)["entries"])["impl"], t(engine))
    assert served["reported"]  # the REPORT under review counts: a new one supersedes it
    assert _yield_info(t(engine), "impl", {})["omitted"] is False  # a delegate is no omitted sub-item
    second = change(engine, "impl", repo, "2\n")
    helper = fit(engine, "impl/review")
    assert helper["rounds"] == 2 and helper["handoff"] == second and item_state(t(engine), "impl/review") == "ready"
    assert fit(engine, "impl")["attempts"] == 1
    review(engine, "impl/review", repo, PASS)
    assert item_state(t(engine), "impl") == "done" and fit(engine, "impl/review")["attempts"] == 1
    assert [k for k in items_of(t(engine)["entries"])] == ["impl", "impl/review"]
    assert not wakes(engine)


def test_max_rounds_blocks_the_item_and_wakes_the_planner(engine, repo):
    add(engine, impl("impl", next="done"))
    for n in range(3):
        change(engine, "impl", repo, f"{n + 1}\n")
        review(engine, "impl/review", repo, FAIL)
    assert item_state(t(engine), "impl") == "blocked"
    assert [b.key for b in why_idle(t(engine)).blocked] == ["impl"]
    woke = reconcile_idle(t(engine))
    assert isinstance(woke, Wake) and woke.why["kind"] == "stuck"


def test_halt_policy_uses_only_halting_values_and_stop_wins():
    policy = {"default": "resume", "redesign": "stop"}
    f = Field.from_dict({**REVIEW, "on_halt": policy})
    assert f.stops_on(["fail", "redesign"]) and not f.stops_on(["fail"])
    for bad in ({}, {"default": "ignore"}, {"default": "stop", "fail": None}, ["stop"]):
        with pytest.raises(ValueError, match="on_halt"):
            Field.from_dict({**REVIEW, "on_halt": bad})


@pytest.fixture
def legacy_engine(engine, legacy_coding_fleet):
    """Pin the coding form before the first post-upgrade delegation."""
    engine.pin_task_fleet("t1", legacy_coding_fleet)
    assert not any(e["action"] == "DELEGATE" for e in t(engine)["entries"])
    return engine


def test_new_coding_step_without_a_gate_finishes_without_delegation(engine, repo):
    add(engine, Item("impl", "Update the parser", "implementer", next="done"))
    change(engine, "impl", repo, "1\n")
    assert item_state(t(engine), "impl") == "done"
    assert not any(e["action"] == "DELEGATE" for e in t(engine)["entries"])


@pytest.mark.parametrize("redesign_first", [False, True])
def test_single_finish_even_after_early_redesign(legacy_engine, repo, redesign_first):
    engine = legacy_engine
    add(engine, Item("impl", "Update the parser", "implementer", next="down"),
        impl("down", staged=True, next="done"))
    redesign = {"verdict": "redesign", "findings": "wrong layer"}
    change(engine, "impl", repo, "1\n")
    review(engine, "impl/review", repo, redesign if redesign_first else FAIL)
    if not redesign_first:
        assert not wakes(engine)
        change(engine, "impl", repo, "2\n")
        review(engine, "impl/review", repo, FAIL)
    assert fit(engine, "impl")["review_state"] == "planner"
    wake = reconcile_idle(t(engine))
    assert isinstance(wake, Wake) and wake.why["scope"] == "impl"
    assert engine.wake_director("t1", "planner", wake.why)
    assert not engine.wake_director("t1", "planner", wake.why)
    planner = next(k for k in items_of(t(engine)["entries"]) if k.startswith("planner@"))
    engine.report_item("t1", planner, "Only fix the parser", roles=ROLES, retry=["impl"])
    assert fit(engine, "impl")["review_state"] == "finish"
    with pytest.raises(ItemRejected, match="not blocked"):
        engine.retry_item("t1", "impl")
    change(engine, "impl", repo, "3\n")
    review(engine, "impl/review", repo, redesign)
    assert fit(engine, "impl")["review_state"] == "human"
    assert not wakes(engine)
    assert fit(engine, "down")["state"] == "staged"
    with pytest.raises(ItemRejected, match="--note"):
        engine.retry_item("t1", "impl", human=True, prompt="  ")
    with pytest.raises(ItemRejected, match="--note"):
        engine.retry_item("t1", "impl", author="human", prompt="spoof")
    with pytest.raises(ItemRejected, match="--note"):
        engine.reply_task("t1", "another try", item="impl", open=False)
    engine.add_items("t1", [Item("plan", "Retry", "planner")], roles=ROLES, from_handler=True)
    with pytest.raises(ItemRejected, match="--note"):
        engine.report_item("t1", "plan", "Again", roles=ROLES, retry=["impl"])
    engine.retry_item("t1", "impl", human=True, prompt="verify the correction")
    change(engine, "impl", repo, "4\n")
    assert fit(engine, "impl/review")["rounds"] == 1
    review(engine, "impl/review", repo, FAIL)
    assert not fit(engine, "impl").get("review_state") and not wakes(engine)
    assert fit(engine, "down")["state"] == "staged"
    change(engine, "impl", repo, "5\n")
    review(engine, "impl/review", repo, PASS)
    assert not fit(engine, "impl").get("review_state")
    assert fit(engine, "down")["state"] == "open"


@pytest.mark.parametrize("git", [True, False])
def test_no_diff_or_no_git_completes_at_once(engine, repo, tmp_path, git):
    cwd = repo
    if not git:
        cwd = tmp_path / "plain"
        cwd.mkdir()
    add(engine, impl("impl", next="done"))
    Run(engine, "impl", cwd).report({"tests": "ok"})
    assert item_state(t(engine), "impl") == "done" and fit(engine, "impl")["form_values"]["review"] is None
    assert "impl/review" not in items_of(t(engine)["entries"])


def test_an_agent_cannot_fill_a_role_field_and_a_creator_may_switch_it_off(engine, repo):
    schema = (Field.from_dict(REVIEW),)
    for value in ("pass", None, ""):
        with pytest.raises(FormRejected, match="resolved by role 'reviewer', not filled directly"):
            validate_form(schema, {"review": value}, filler="agent")
    with pytest.raises(ValueError):
        Field(name="x", role="reviewer")
    add(engine, impl("impl", next="done"))
    run = Run(engine, "impl", repo)
    with pytest.raises(ItemRejected, match="not filled directly"):
        run.report({"tests": "ok", "review": "pass"})
    off = Item(key="off", title="off", role="implementer", next="done",
               form={"fields": [{"name": "tests"}, {**REVIEW, "value": {"role": None}}]})
    add(engine, off)
    change(engine, "off", repo, "9\n")
    assert item_state(t(engine), "off") == "done"
    lines = form_output_lines([REVIEW], None)
    assert "The harness delegates `review` to reviewer after you report: never pass it." in lines
    assert "<review>" not in lines


def test_a_change_after_the_pass_expires_the_resolved_tree(engine, repo):
    add(engine, impl("impl", next="down"), impl("down", staged=True, next="done"))
    change(engine, "impl", repo, "1\n")
    review(engine, "impl/review", repo, PASS)
    engine.reply_task("t1", "why?", author="human", item="impl")
    Run(engine, "impl", repo).report({"tests": "ok"})  # a text-only answer keeps the verdict
    assert item_state(t(engine), "impl") == "done" and item_state(t(engine), "impl/review") == "done"
    engine.reply_task("t1", "tweak it", author="human", item="impl")
    change(engine, "impl", repo, "2\n")
    assert fit(engine, "impl")["form_values"]["review"] == {"role": "reviewer"}
    assert item_state(t(engine), "impl/review") == "ready"
    review(engine, "impl/review", repo, PASS)
    assert item_state(t(engine), "impl") == "done" and fit(engine, "impl")["next_chosen"] == ["down"]
    assert not wakes(engine)


def test_a_container_reviews_once_after_every_step(engine, repo):
    add(engine, Item(key="feat", title="feature", role=None, next="after"),
        impl("after", staged=True, next="done"))
    add(engine, impl("impl-1", parent="feat", next="impl-2"),
        impl("impl-2", parent="feat", staged=True, after=("impl-1",), next="done"))
    change(engine, "impl-1", repo, "1\n")
    assert "feat/review" not in items_of(t(engine)["entries"])
    assert item_state(t(engine), "impl-2") == "ready" and item_state(t(engine), "feat") != "done"
    change(engine, "impl-2", repo, "2\n")
    helper = items_of(t(engine)["entries"])["feat/review"]
    assert helper.parent == "feat" and fit(engine, "feat/review")["delegated_for"]["item"] == "impl-2"
    assert [a["item"] for a in item_work(helper, t(engine))["after"]] == ["impl-1", "impl-2"]
    assert item_state(t(engine), "impl-1") == "waiting" and fit(engine, "after")["state"] == "staged"
    review(engine, "feat/review", repo, FAIL)
    assert item_state(t(engine), "impl-2") == "ready"
    change(engine, "impl-2", repo, "3\n")
    review(engine, "feat/review", repo, PASS)
    assert item_state(t(engine), "impl-1") == item_state(t(engine), "impl-2") == "done"
    assert [c.key for c in board(t(engine)).ready_containers()] == ["feat"]
    engine.report_item("t1", "feat", "closed", roles=ROLES, returns={})
    assert fit(engine, "after")["state"] == "open"


def test_blocked_final_reviewer_cannot_trigger_another_writer_turn(legacy_engine, repo):
    engine = legacy_engine
    add(engine, Item("impl", "Update the parser", "implementer", next="done"))
    change(engine, "impl", repo, "1\n")
    review(engine, "impl/review", repo, {"verdict": "redesign", "findings": "wrong layer"})
    engine.retry_item("t1", "impl")
    change(engine, "impl", repo, "2\n")
    engine.block_item("t1", "impl/review", "tests unavailable")
    assert fit(engine, "impl")["review_state"] == "human"
    assert not wakes(engine)
    with pytest.raises(ItemRejected, match="blocked parent"):
        engine.retry_item("t1", "impl/review")
    engine.retry_item("t1", "impl", human=True, prompt="restored")
    change(engine, "impl", repo, "2\n")
    review(engine, "impl/review", repo, PASS)
    assert item_state(t(engine), "impl") == "done"


def test_scoped_reviews_keep_parallel_siblings_independent(legacy_engine, repo):
    engine = legacy_engine
    add(engine, Item("feature", "feature", None))
    add(engine, *(Item(key, "implement " + key, "implementer", parent="feature", next="done")
                  for key in ("first", "second")))
    change(engine, "first", repo, "1\n")
    assert item_state(t(engine), "first/review") == "ready"
    change(engine, "second", repo, "2\n")
    helper = items_of(t(engine)["entries"])["second/review"]
    assert [a["item"] for a in item_work(helper, t(engine))["after"]] == ["second"]
    review(engine, "first/review", repo, {"verdict": "redesign", "findings": "wrong layer"})
    assert reconcile_stops(t(engine)).why["scope"] == "feature"
    review(engine, "second/review", repo, FAIL)
    assert item_state(t(engine), "second") == "ready"
    assert fit(engine, "first")["review_state"] == "planner"
    change(engine, "second", repo, "3\n")
    review(engine, "second/review", repo, PASS)
    assert item_state(t(engine), "second") == "done"
    assert fit(engine, "first")["review_state"] == "planner"


def test_a_blocked_delegate_returns_to_the_item_and_a_dropped_one_waives(engine, repo):
    add(engine, impl("impl", next="done"))
    change(engine, "impl", repo, "1\n")
    engine.block_item("t1", "impl/review", "API down")
    assert item_state(t(engine), "impl") == "ready"
    assert handoff_return(t(engine), "impl") == {"impl/review": {"blocked": True, "reason": "API down"}}
    engine.retry_item("t1", "impl/review")
    assert item_state(t(engine), "impl") == "waiting" and item_state(t(engine), "impl/review") == "ready"
    engine.drop_items("t1", ["impl/review"], "not needed", author="human")
    assert item_state(t(engine), "impl") == "done"


def test_both_sides_resume_their_own_session_through_the_runner(tmp_path, repo):
    """§6.2 through the real runner: a bounced item and a reopened delegate continue their sessions."""
    e = bound_engine(str(tmp_path / "h"), embedder=FakeEmbedder())
    e.declare_task(None, title="Roles", auto=True)
    add(e, impl("impl", next="done"))
    seen = []

    def run(key, form, edit=None):
        role = items_of(t(e)["entries"])[key].role
        work = item_work(items_of(t(e)["entries"])[key], t(e))
        def command(ctx):
            seen.append((key, ctx.resume, ctx.session_id, worker_prompt(ctx)))
            if edit:
                (repo / "a.txt").write_text(edit)
            return ["true"]

        spec = RoleSpec(name=role, author=f"claude-{role}", command=command, timeout=60)
        out = agent_runner.run(tmp_path / "h", TEST_PROJECT,
                               RunAssignment(task="t1", cwd=str(repo), work=work, item=key), spec,
                               popen=lambda *a, **kw: subprocess.Popen(["echo", "{}"], **kw))
        assert out["outcome"] == "ok", out
        started = [r for r in t(e)["entries"] if r.get("action") == "AGENT_STARTED"][-1]
        e.report_item("t1", key, "done", roles=ROLES, form=dict(form))
        return started

    run("impl", {"tests": "ok"}, edit="1\n")
    run("impl/review", FAIL)
    third = run("impl", {"tests": "ok"}, edit="2\n")
    fourth = run("impl/review", PASS)
    assert [(k, resumed) for k, resumed, _, _ in seen] == [
        ("impl", False), ("impl/review", False), ("impl", True), ("impl/review", True)]
    assert seen[2][2] == seen[0][2] and seen[3][2] == seen[1][2]
    assert "<handoff_return>" in seen[2][3] and '"findings": "bug"' in seen[2][3]
    assert "<handoff_return>" in seen[3][3] and "reported again" in seen[3][3]
    # the second review lists what changed since the tree its first review was started on
    assert "cumulative diff" not in seen[1][3]
    assert "- cumulative diff | since your last review | 1 files, +1/-1" in seen[3][3]
    increment = e.resolve_ref_path("refs/t1/impl+review.incr.diff").read_text()
    assert "-1\n+2\n" in increment
    assert third["work"]["handoff"] == ["impl/review"] and fourth["work"]["handoff"] == ["impl"]
    assert item_state(t(e), "impl") == "done" and fit(e, "impl")["attempts"] == 1
    assert Replay().feed(t(e)["entries"]).items == fold(t(e)["entries"] + t(e)["patches"])


def test_long_findings_travel_by_reference_through_the_delegation(engine, repo):
    add(engine, impl("impl", next="done"))
    change(engine, "impl", repo, "1\n")
    long = "---\ntitle: Bug\ndescription: Cache bug found\n---\n\nbug: " + "x" * 400
    first = review(engine, "impl/review", repo, {"verdict": "fail", "findings": long})
    back = handoff_return(t(engine), "impl")["impl/review"]["form"]["findings"]
    assert back["value"] == "refs/t1/impl_review-1-findings.md" and back["chars"] == len(long)
    rec = next(r for r in t(engine)["entries"] if r.get("id") == first)
    assert long not in str(rec)
    change(engine, "impl", repo, "2\n")
    review(engine, "impl/review", repo, {"verdict": "pass", "findings": long + "!"})
    assert fit(engine, "impl")["form_values"]["review"]["verdict"] == "pass"
    assert long not in str(t(engine)["entries"])
    assert engine.resolve_ref_path(back["value"]).read_text() == long


def test_a_refused_write_leaves_no_files(engine):
    add(engine, Item(key="a", title="do a", role="implementer", form=dict(IMPL), next="done"))
    form = {"tests": "---\ntitle: T\ndescription: D\n---\n\n" + "x" * 400}

    def boom(_):
        raise RuntimeError("attach failed")

    with pytest.raises(RuntimeError):
        engine.report_item("t1", "a", "done", roles=ROLES, form=form, before_write=boom)
    with pytest.raises(ItemRejected, match="summary: .*; nope"):
        engine.report_item("t1", "a", "", roles=ROLES, form={**form, "nope": "1"})
    assert not list(engine.refs_dir("t1").glob("*.md"))
    engine.resolve_task("t1", "stop", outcome="ABANDONED", notes="n" * 301)
    with pytest.raises(TaskClosedError):
        engine.report_item("t1", "a", "done", roles=ROLES, form=form)
    [saved] = engine.refs_dir("t1").glob("*.md")
    assert saved.read_text() == "n" * 301
    assert t(engine)["entries"][-1]["refs"][-1]["value"] == f"refs/t1/{saved.name}"


def test_a_persons_long_answer_is_saved_too(engine):
    add(engine, Item(key="q", title="Which port?", role="human", form={"fields": [{"name": "why", "fill": "input"}]}))
    engine.report_item("t1", "q", "answered", roles=ROLES, form={"why": "w" * 301}, author="human")
    ref = fit(engine, "q")["form_values"]["why"]["value"]
    assert ref == "refs/t1/q-1-why.md" and engine.resolve_ref(ref)["content"] == "w" * 301
    # a person's answer carries no header, and the materials list still gives it a readable row
    add(engine, Item(key="use", title="Use the port", role="implementer", after=("q",)))
    from blast.agents.runner import RunContext
    from pathlib import Path
    work = RunAssignment(task="t1", cwd="/c", work=item_work(items_of(t(engine)["entries"])["use"], t(engine)),
                         item="use").work
    out = worker_prompt(RunContext(home=Path(engine.root), project=TEST_PROJECT, task="t1", role="implementer",
                                   author="a", cwd="/c", work=work, session_id="s", resume=False, item="use",
                                   increment=None))
    row = next(l for l in out.splitlines() if f"`blast bb ref {ref}`" in l)
    assert row.startswith("- ") and "| " in row


def test_a_redesign_verdict_resumes_the_implementer_with_findings_and_does_not_wake_the_planner(engine, repo):
    add(engine, Item(key="impl", title="do impl", role="implementer", next="done",
                     form={"fields": [{"name": "tests", "required": True}, REVIEW]}))
    change(engine, "impl", repo, "1\n")
    # the reviewer's own schema (reviewer.yaml): redesign is an option and halts like fail
    from blast.core.forms import BUILTIN_TEMPLATES
    verdict = BUILTIN_TEMPLATES["reviewer"].field("verdict")
    assert "redesign" in verdict.options and set(verdict.halt_on) == {"fail", "redesign"}
    first = review(engine, "impl/review", repo, {"verdict": "redesign", "findings": "wrong layer"})
    assert item_state(t(engine), "impl") == "ready" and fit(engine, "impl")["handoff"] == first
    assert handoff_return(t(engine), "impl")["impl/review"]["form"] == {
        "lang": "en", "output_lang": "en", "verdict": "redesign", "findings": "wrong layer"} or \
        handoff_return(t(engine), "impl")["impl/review"]["form"]["findings"] == "wrong layer"
    assert not wakes(engine)


def test_implementer_design_notes_are_optional():
    from blast.core.forms import BUILTIN_TEMPLATES
    tpl = BUILTIN_TEMPLATES["implementer"]
    assert tpl.field("approach") is None and tpl.field("approach_reason") is None
    assert not tpl.field("notes").required
    base = {"tests": "ok", "output_lang": "en"}
    validate_form(tpl.fields, base, filler="agent")


def test_implementer_notes_reach_the_delegated_reviewer(legacy_engine, repo):
    engine = legacy_engine
    add(engine, Item("impl", "Update the parser", "implementer"))
    run = Run(engine, "impl", repo)
    (repo / "a.txt").write_text("1\n")
    notes = "Kept the old parser for compatibility with saved tasks."
    run.report({"tests": "ok", "notes": notes})
    task = t(engine)
    reviewer = items_of(task["entries"])["impl/review"]
    assert item_work(reviewer, task)["after"][0]["form"]["notes"] == notes


# -- phase: before / on_halt: stop (generic role-field attributes) ---------------------------

PRE = {"name": "pre", "type": "role", "role": "reviewer", "phase": "before", "on_halt": "stop"}
PRE_FORM = {"fields": [{"name": "tests"}, PRE]}
CALLS = {"verdict": "fail", "findings": "unclear"}


def pre_impl(key, form=None, **kw):
    return Item(key=key, title=f"do {key}", role="implementer", form=form or dict(PRE_FORM), **kw)


def test_before_and_on_halt_are_role_field_attributes():
    f = Field.from_dict(PRE)
    assert (f.phase, f.on_halt) == ("before", "stop")
    assert Field.from_dict(REVIEW).phase == "after" and Field.from_dict(REVIEW).on_halt == "resume"
    assert Field.from_dict(PRE).to_dict()["phase"] == "before"
    for bad in ({"phase": "now"}, {"on_halt": "x"}, {"phase": "before", "when": "has_diff"}):
        with pytest.raises(ValueError):
            Field.from_dict({**PRE, **bad})
    with pytest.raises(ValueError):
        Field(name="x", type="text", phase="before")


def test_a_before_field_delegates_on_activation_and_the_item_starts_after_it_passes(engine, repo):
    add(engine, pre_impl("impl", next="done"))
    helper = items_of(t(engine)["entries"])["impl/pre"]
    assert (helper.role, helper.parent) == ("reviewer", "impl")
    assert item_state(t(engine), "impl") == "waiting" and fit(engine, "impl")["turns"] == 0
    assert item_state(t(engine), "impl/pre") == "ready"
    assert [i.key for i in ready_keys(engine)] == ["impl/pre"]
    rid = review(engine, "impl/pre", repo, PASS)
    assert item_state(t(engine), "impl") == "ready" and [i.key for i in ready_keys(engine)] == ["impl"]
    value = fit(engine, "impl")["form_values"]["pre"]
    assert value["report"] == rid and value["phase"] == "before" and value["verdict"] == "pass"
    change(engine, "impl", repo, "1\n")  # the tree moved since the pass: a before field stays settled
    assert item_state(t(engine), "impl") == "done" and fit(engine, "impl")["attempts"] == 1
    assert fit(engine, "impl")["form_values"]["pre"]["report"] == rid


def test_a_prefilled_null_delegates_nothing(engine, repo):
    off = pre_impl("off", form={"fields": [{"name": "tests"}, {**PRE, "value": {"role": None}}]}, next="done")
    add(engine, off)
    assert "off/pre" not in items_of(t(engine)["entries"])
    assert item_state(t(engine), "off") == "ready"
    change(engine, "off", repo, "1\n")
    assert item_state(t(engine), "off") == "done"


def test_on_halt_stop_blocks_the_item_unrun_and_wakes_the_planner_once(engine, repo):
    add(engine, pre_impl("impl", next="done"), impl("other", next="done"))  # other work keeps the task busy
    review(engine, "impl/pre", repo, CALLS)
    assert item_state(t(engine), "impl") == "blocked" and fit(engine, "impl")["turns"] == 0
    assert not fit(engine, "impl").get("handoff") and "impl" not in [i.key for i in ready_keys(engine)]
    stop = reconcile_stops(t(engine))
    assert stop is not None and stop.why["kind"] == "route_stop"
    assert stop.why["stops"] == [{"key": "impl", "kind": "blocked"}]
    assert engine.wake_director("t1", "planner", stop.why) is not None
    assert engine.wake_director("t1", "planner", stop.why) is None  # the same stop never wakes it twice


def test_on_halt_resume_is_the_default_and_hands_the_findings_back(engine, repo):
    resume = {"fields": [{"name": "tests"}, {**PRE, "on_halt": "resume"}]}
    add(engine, pre_impl("impl", form=resume, next="done"))
    review(engine, "impl/pre", repo, CALLS)
    assert item_state(t(engine), "impl") == "ready"
    assert handoff_return(t(engine), "impl")["impl/pre"]["form"]["findings"] == "unclear"


def ready_keys(e):
    from blast.core.items import ready
    return ready(t(e), director_roles=("planner",))


@pytest.mark.parametrize("gated", [False, True])
@pytest.mark.parametrize("snapshot", ["engine", "legacy_engine"])
def test_coding_flow_only_reviews_explicit_gates(request, snapshot, repo, gated):
    engine = request.getfixturevalue(snapshot)
    if snapshot == "engine":
        engine.pin_task_fleet("t1", engine.fleet())
    engine.add_items("t1", [Item("planner@1", "Plan", "planner")], roles=ROLES, from_handler=True)
    step = {"type": "step", "key": "impl", "role": "implementer", "input_prompt": "Update parser"}
    flow = {"type": "review", "work": step} if gated else step
    engine.report_item("t1", "planner@1", "Plan", roles=ROLES, flow=flow)
    writer = Run(engine, "impl", repo)
    (repo / "a.txt").write_text("1\n")
    engine.report_item("t1", "impl", "Updated parser", roles=ROLES, form={"tests": "ok"})
    ctx = agent_runner.RunContext(engine.root, TEST_PROJECT, "t1", "implementer", "agent",
                                  str(repo), {}, "s-impl", False, item="impl")
    git = agent_runner._record_git(engine, ctx, writer.run, writer.run["base_tree"])
    assert git and git["diff_ref"]
    engine.finish_run("t1", writer.run["id"], "ok", data={"git": git})
    if gated:
        assert item_state(t(engine), "impl/review") == "ready"
        review(engine, "impl/review", repo, PASS)
    state = t(engine)
    assert item_state(state, "impl") == "done"
    assert not any(e["action"] == "DELEGATE" for e in state["entries"])
    reviewers = [k for k, item in items_of(state["entries"]).items() if item.role == "reviewer"]
    assert reviewers == (["impl/review"] if gated else [])


def test_cli_delegates_to_pinned_custom_role_after_project_switch(engine, repo, monkeypatch, capsys):
    from dataclasses import replace
    from blast.cli import main

    fleet = engine.fleet()
    impl_role = fleet.roles["implementer"]
    qa = replace(fleet.roles["reviewer"], name="qa")
    field = Field.from_dict({**REVIEW, "role": "qa"})
    roles = {**fleet.roles, "qa": qa, "implementer": replace(impl_role, form_fields=(*impl_role.form_fields, field))}
    custom = replace(fleet, name="team", roles=roles)
    engine.pin_task_fleet("t1", custom)
    add(engine, Item("impl", "Implement parser", "implementer", next="done"))
    engine = bound_engine(str(engine.root), embedder=FakeEmbedder())
    assert "qa" not in engine.fleet().roles
    writer = Run(engine, "impl", repo)
    (repo / "a.txt").write_text("1\n")
    args = ["bb", "report", "t1", "--item", "impl", "--summary", "Parser", "--field", "tests=ok"]
    before = engine.board_file("t1").read_bytes()
    monkeypatch.setenv("BLAST_PLAN_ROLES", "implementer")
    assert main(args, engine=engine) != 0
    assert "cannot be delegated to role 'qa'" in capsys.readouterr().err
    assert engine.board_file("t1").read_bytes() == before
    monkeypatch.setenv("BLAST_PLAN_ROLES", "implementer,qa")
    assert main(args, engine=engine) == 0
    engine.finish_run("t1", writer.run["id"], "ok")
    assert items_of(t(engine)["entries"])["impl/review"].role == "qa"
    assert main(["bb", "report", "t1", "--item", "impl/review", "--summary", "Approved",
                 "--field", "verdict=pass", "--field", "findings=ok"], engine=engine) == 0
    assert item_state(t(engine), "impl") == "done"


def test_pre_flow_board_replays_in_cli_and_dashboard(tmp_path, capsys):
    """Captured with 15562da before FLOW existed, with the temporary cwd and hostname anonymized."""
    import json
    from pathlib import Path
    from blast.cli import main
    from blast.setup.projects import load_project
    from blast.dashboard import replay_blackboard

    engine = bound_engine(str(tmp_path), embedder=FakeEmbedder())
    board_file = engine.board_file("t1")
    board_file.parent.mkdir(parents=True, exist_ok=True)
    original = (Path(__file__).parent / "fixtures" / "delegated-review.jsonl").read_bytes()
    board_file.write_bytes(original)
    assert main(["bb", "show", "t1", "--json"], engine=engine) == 0
    cli = json.loads(capsys.readouterr().out)["items"]["items"]
    dashboard = replay_blackboard(load_project(tmp_path, TEST_PROJECT))["tasks"][0]["items"]
    for rows in (cli, dashboard):
        assert [(r["key"], r.get("parent"), r.get("by"), r["role"], r["state"]) for r in rows] == [
            ("impl", None, None, "implementer", "done"),
            ("impl/review", "impl", "impl", "reviewer", "done"),
        ]
        assert rows[0]["transfer"]["dispositions"] == {"t1.5": "verified"}
        assert not rows[0]["transfer"]["open"]
    assert dashboard[1]["turns"] == 2
    assert board_file.read_bytes() == original


@pytest.mark.parametrize("custom", [False, True], ids=["old-coding", "custom-fleet"])
def test_restart_before_first_delegation_preserves_review_and_rework(engine, repo, legacy_coding_fleet, custom):
    from dataclasses import replace

    fleet = legacy_coding_fleet
    if custom:
        impl_role = fleet.roles["implementer"]
        fields = tuple(Field.from_dict(REVIEW) if f.name == "review" else f for f in impl_role.form_fields)
        fleet = replace(fleet, name="team", roles={**fleet.roles, "implementer": replace(impl_role, form_fields=fields)})
    engine.pin_task_fleet("t1", fleet)
    add(engine, Item("impl", "Implement parser", "implementer", next="done"))
    assert not any(e["action"] == "DELEGATE" for e in t(engine)["entries"])

    reopened = bound_engine(str(engine.root), embedder=FakeEmbedder())
    assert "review" not in {f.name for f in reopened.fleet().roles["implementer"].form_fields}
    change(reopened, "impl", repo, "1\n")
    assert item_state(t(reopened), "impl/review") == "ready"
    review(reopened, "impl/review", repo, FAIL)
    assert item_state(t(reopened), "impl") == "ready"
    change(reopened, "impl", repo, "2\n")
    review(reopened, "impl/review", repo, PASS)
    state = t(reopened)
    assert [r["rounds"] for r in state["entries"] if r["action"] == "DELEGATE"] == [1, 2]
    assert item_state(state, "impl") == item_state(state, "impl/review") == "done"
