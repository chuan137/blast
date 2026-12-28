"""The stricter Audit gate: a promotion must say what it changes; a new action `hold` keeps a candidate that
only this machine can settle; held candidates are not sent again; the log keeps `changes` and holds; a
credential in `changes` never reaches the log or the official memory.

Interface (the implementer's; this file is the spec):

    blast.memory.staging_audit.check_batch(raw, candidates, offered, code_root, outcome="RESOLVED")
        -> {"accepted": [...], "rejected": [{"ids", "reason"}], "pending": [...], "error": str or None}
    Decisions gain two things:
      - "changes": one sentence naming the later tasks that will act differently. Required and non-blank for
        promote, merge and supersede (at most 300 characters). Not needed for drop and hold.
      - action "hold": reason_code is exactly "local_environment"; evidence must include a turn quote from
        the candidate's own excerpt. Applied: the candidate's status is "held" with reason "local_environment".
        No official memory, no index line. Plain runs, the watcher and --retry-held never send it again.
        A candidate held by three failed reviews stays retryable by --retry-held, as before.
    Staging: `blast mem staging --status held` lists it with its reason (text and --json).
    Log: audit.jsonl keeps each decision's "changes" and "hold" decisions.

Model: the fake `claude` of tests/audit_fakes.py. Nothing calls a real model. Assertions are about
statuses, decisions, logs and memory, never the wording of the prompt.

Classes of test: unit (check_batch: a table of rules) and feature (through `blast mem audit` and the watcher).
"""
import importlib
import json
import time
from types import SimpleNamespace

import pytest

from audit_fakes import (ENV_TOKEN, FAKE_KEY, PROJECT, audit_home, audit_log, fake_claude, make_repo,  # noqa: F401
                         official_rows, run_cli, seed, staged_status, staging_dir)
from fakes import FakeEmbedder, bound_engine
from blast.memory.staging_audit import check_batch
from blast.setup.projects import add_root, set_env

PORT_DOC = "Redis runs on port 6380 in this repo."
USER_1 = "Remember: redis runs on port 6380 in this repo"
USER_2 = "Remember: the cache TTL is 30 seconds"
USER_3 = "Remember: the team decided to keep the queue at four workers"
CHANGES = "Later tasks that touch the Redis port must read src/app.py before they change it."
HOLD_SUMMARY = "This laptop's shell profile sets the Redis port to 6380."
HOLD_INDEX = "- Local shell sets Redis port 6380"
MIN = 60
DAY = 86400
ABSENT = object()


def need(module, name):
    """The named object of a module that may not exist yet: a missing one fails as an assertion."""
    try:
        return getattr(importlib.import_module(module), name)
    except (ImportError, AttributeError) as e:
        raise AssertionError(f"{module}.{name} does not exist yet ({e})") from None


# -- unit fixtures and builders ----------------------------------------------------------------------

@pytest.fixture
def root(tmp_path):
    """The export copy of the repository: one code file and one doc, for code and doc citations."""
    r = tmp_path / "copy"
    (r / "src").mkdir(parents=True)
    (r / "docs").mkdir()
    (r / "src" / "app.py").write_text("PORT = 6380\nDEBUG = False\n")
    (r / "docs" / "README.md").write_text(PORT_DOC + "\n")
    return r


def candidate(cid, turn_id, user, *, ended, category="constraint"):
    return {"id": cid, "category": category, "summary": f"summary of {cid}", "ended": ended,
            "excerpt": {"user": user, "transcript": f"USER: {user}\nASSISTANT: Noted."},
            "source": {"turn_id": turn_id, "task": "t9", "repo": "/w/repo", "commit": "a" * 40}}


@pytest.fixture
def cands():
    return [candidate("e_c1", "x_c1", USER_1, ended=1000.0),
            candidate("e_c2", "x_c2", USER_2, ended=1100.0),
            candidate("e_c3", "x_c3", USER_3, ended=1200.0, category="decision")]


OFFERED = {"e_old": {"ended": 900.0, "summary": "Redis runs on port 6379 in this repo.", "category": "constraint"}}


def turn_ev(turn_id, quote):
    return {"kind": "turn", "ref": turn_id, "quote": quote}


def search_ev(pattern):
    return {"kind": "search", "ref": pattern, "quote": ""}


def code_ev(ref, quote):
    return {"kind": "code", "ref": ref, "quote": quote}


def doc_ev(ref, quote):
    return {"kind": "doc", "ref": ref, "quote": quote}


def base(ids, action, **extra):
    return {"ids": list(ids), "action": action, "category": "constraint", "summary": "Redis runs on port 6380 in this repo.",
            "index_line": "- Redis listens on 6380 in this repo", "scope": ["in this repo"],
            "supersedes": [], "evidence": [], **extra}


def legal_promotion(action):
    """A decision of the given action that is legal in every respect but possibly `changes`."""
    if action == "promote":
        return base(["e_c1"], "promote", evidence=[turn_ev("x_c1", "redis runs on port 6380"), search_ev("redis 6380")])
    if action == "merge":
        return base(["e_c1", "e_c2"], "merge",
                    evidence=[turn_ev("x_c1", "redis runs on port 6380"), turn_ev("x_c2", "cache TTL is 30 seconds")])
    return base(["e_c1"], "supersede", supersedes=["e_old"], evidence=[code_ev("src/app.py:1", "PORT = 6380")])


def legal_drop_of_c3():
    """Another candidate of the same batch, legal, so a refusal can be seen not to stop it."""
    return base(["e_c3"], "drop", reason_code="not_reusable", evidence=[turn_ev("x_c3", USER_3)])


def legal_hold(cid="e_c1", *, reason_code="local_environment", evidence=None):
    return base([cid], "hold", reason_code=reason_code,
                evidence=[turn_ev("x_c1", "redis runs on port 6380")] if evidence is None else evidence)


def run(decisions, cands, root, offered=OFFERED):
    return check_batch(json.dumps({"decisions": decisions}), cands, offered, root, outcome="RESOLVED")


def accepted_ids(res):
    return {i for d in res["accepted"] for i in d["ids"]}


def rejected_ids(res):
    return {i for r in res["rejected"] for i in r["ids"]}


def assert_refused(res, cid):
    assert res["error"] is None, res["error"]
    assert cid not in accepted_ids(res), res["accepted"]
    assert cid in rejected_ids(res), res["rejected"]
    assert cid in res["pending"], res["pending"]


# -- promotion must say what it changes -------------------------------------------------------------

BAD_CHANGES = [
    pytest.param(ABSENT, id="missing"),
    pytest.param(None, id="null"),
    pytest.param("", id="empty"),
    pytest.param("   \n\t ", id="blank"),
    pytest.param(42, id="number"),
    pytest.param(["read src/app.py first"], id="list"),
    pytest.param("x" * 301, id="301-characters"),
]


@pytest.mark.unit
@pytest.mark.parametrize("action", ["promote", "merge", "supersede"])
@pytest.mark.parametrize("value", BAD_CHANGES)
def test_a_promotion_without_a_usable_changes_is_refused_and_stays_pending(action, value, root, cands):
    d = legal_promotion(action)
    if value is ABSENT:
        d.pop("changes", None)
    else:
        d["changes"] = value
    cid = d["ids"][0]

    res = run([d, legal_drop_of_c3()], cands, root)

    assert_refused(res, cid)
    assert "e_c3" in accepted_ids(res), "another candidate of the same batch is not affected"
    assert "e_c3" not in res["pending"]


@pytest.mark.unit
@pytest.mark.parametrize("action", ["promote", "merge", "supersede"])
@pytest.mark.parametrize("value", [
    pytest.param("x", id="one-character"),
    pytest.param("x" * 300, id="300-characters"),
    pytest.param("改" * 300, id="300-cjk-characters"),
])
def test_a_usable_changes_of_1_to_300_characters_is_accepted_and_kept(action, value, root, cands):
    d = legal_promotion(action)
    d["changes"] = value

    res = run([d], cands, root)

    assert res["error"] is None, res["error"]
    assert d["ids"][0] in accepted_ids(res), res
    accepted = next(x for x in res["accepted"] if d["ids"][0] in x["ids"])
    assert accepted.get("changes") == value, "the decision keeps what it says it changes"


@pytest.mark.unit
def test_a_drop_needs_no_changes(root, cands):
    d = base(["e_c1"], "drop", reason_code="documented", evidence=[doc_ev("docs/README.md:1", PORT_DOC)])
    res = run([d], cands, root)
    assert res["error"] is None, res["error"]
    assert "e_c1" in accepted_ids(res), res


# -- hold: only what this machine decides --------------------------------------------------------------

@pytest.mark.unit
def test_a_legal_hold_with_a_turn_quote_is_accepted_and_needs_no_changes(root, cands):
    res = run([legal_hold()], cands, root)
    assert res["error"] is None, res["error"]
    assert "e_c1" in accepted_ids(res), res
    assert next(x for x in res["accepted"] if "e_c1" in x["ids"])["action"] == "hold"


def assert_legal_hold_accepted(root, cands):
    """Control: the same hold with its quote and reason code is accepted, so a refusal below is the rule."""
    res = run([legal_hold()], cands, root)
    assert "e_c1" in accepted_ids(res), res


@pytest.mark.unit
@pytest.mark.parametrize("evidence", [
    pytest.param([], id="no-evidence"),
    pytest.param([search_ev("redis 6380")], id="search-only"),
    pytest.param([turn_ev("x_c1", "the port is 7000 on this laptop")], id="fake-quote"),
    pytest.param([code_ev("src/app.py:1", "PORT = 6380")], id="code-quote-not-a-turn"),
])
def test_a_hold_without_a_real_turn_quote_is_refused(evidence, root, cands):
    assert_legal_hold_accepted(root, cands)
    assert_refused(run([legal_hold(evidence=evidence)], cands, root), "e_c1")


@pytest.mark.unit
@pytest.mark.parametrize("reason_code", ["documented", "snapshot", "not_reusable", "local", None],
                         ids=["documented", "snapshot", "not_reusable", "near-miss", "missing"])
def test_a_hold_with_any_other_reason_code_is_refused(reason_code, root, cands):
    assert_legal_hold_accepted(root, cands)
    assert_refused(run([legal_hold(reason_code=reason_code)], cands, root), "e_c1")


# -- through the CLI and the store -----------------------------------------------------------------------

@pytest.fixture
def world(audit_home, fake_claude, tmp_path):  # noqa: F811
    repo, head = make_repo(tmp_path / "repo")
    eng = bound_engine(audit_home, FakeEmbedder())
    return SimpleNamespace(home=audit_home, repo=repo, head=head, fake=fake_claude, engine=eng)


def later():
    return time.time() + 60


def stage(world, tid, summary, *, user=USER_1, **kw):
    kw.setdefault("task", None)  # lead candidates: the run is `--lead`
    kw.setdefault("role", None)
    kw.setdefault("ended", later())
    return seed(world.home, tid, summary, cwd=world.repo, user=user, **kw)


def answer(fake, *decisions):
    fake.answer(json.dumps({"decisions": list(decisions)}))


def promotion(cid, *, changes=CHANGES, summary="Redis runs on port 6380 in this repo."):
    d = {"ids": [cid], "action": "promote", "category": "constraint", "summary": summary,
         "index_line": "- Redis listens on 6380 in this repo", "scope": ["in this repo"],
         "supersedes": [], "reason_code": None,
         "evidence": [{"kind": "turn", "ref": f"x_{cid}", "quote": "redis runs on port 6380"},
                      {"kind": "search", "ref": "redis 6380", "quote": ""}]}
    if changes is not ABSENT:
        d["changes"] = changes
    return d


def drop_documented(cid):
    return {"ids": [cid], "action": "drop", "category": "observation", "summary": "", "index_line": "",
            "supersedes": [], "reason_code": "documented",
            "evidence": [{"kind": "doc", "ref": "docs/README.md:1", "quote": PORT_DOC}]}


def hold_local(cid):
    return {"ids": [cid], "action": "hold", "category": "constraint", "summary": HOLD_SUMMARY,
            "index_line": HOLD_INDEX, "supersedes": [], "reason_code": "local_environment",
            "evidence": [{"kind": "turn", "ref": f"x_{cid}", "quote": "redis runs on port 6380"}]}


def store(home):
    return need("blast.memory.staging", "StagingStore")(home, PROJECT)


def reason_of(home, cid):
    return store(home).get(cid)["reason"]


def official_ids(home):
    return {r["id"] for r in official_rows(home)}


@pytest.mark.feature
def test_a_promotion_without_changes_through_the_cli_stays_pending_and_writes_no_memory(world, capsys):
    c_missing = stage(world, "x_c1", "Redis runs on port 6380 in this repo.")
    c_doc = stage(world, "x_c2", "The README repeats the port.", category="observation", user="Remember: docs")
    answer(world.fake, promotion(c_missing, changes=ABSENT), drop_documented(c_doc))

    rc, _, _ = run_cli(world.home, capsys, "--lead")

    assert rc == 0
    assert staged_status(world.home, c_missing) == "pending", "no changes, no promotion"
    assert c_missing not in official_ids(world.home), "no official memory from a refused promotion"
    assert staged_status(world.home, c_doc) == "dropped", "a legal drop in the same batch still applies"


@pytest.mark.feature
def test_a_legal_hold_leaves_the_candidate_held_for_local_environment_with_no_memory_and_no_index_line(
        world, capsys):
    c1 = stage(world, "x_c1", HOLD_SUMMARY)
    answer(world.fake, hold_local(c1))

    rc, _, _ = run_cli(world.home, capsys, "--lead")

    assert rc == 0
    assert staged_status(world.home, c1) == "held"
    assert reason_of(world.home, c1) == "local_environment"
    assert c1 not in official_ids(world.home), "a hold writes no official memory"
    index = need("blast.memory.index", "rebuild")(world.home, PROJECT, write=False)
    assert not any(HOLD_SUMMARY in line or HOLD_INDEX in line for line in index), index


@pytest.mark.feature
def test_a_held_candidate_is_not_sent_again_by_a_plain_run_or_by_retry_held_but_a_failed_one_is(world, capsys):
    c_fail = stage(world, "x_fail", "Redis runs on port 6380 in this repo.")
    world.fake.answer("Sorry, I cannot give JSON today.")
    for _ in range(3):  # three failed reviews: the candidate is held by failure
        run_cli(world.home, capsys, "--lead")
    assert staged_status(world.home, c_fail) == "held"

    c_local = stage(world, "x_local", HOLD_SUMMARY)
    answer(world.fake, hold_local(c_local))
    run_cli(world.home, capsys, "--lead")
    assert staged_status(world.home, c_local) == "held" and reason_of(world.home, c_local) == "local_environment"

    calls = world.fake.call_count()
    rc, _, _ = run_cli(world.home, capsys, "--lead")
    assert rc == 0 and world.fake.call_count() == calls, "a plain run does not review a local hold"

    before = world.fake.stdin_of_all_calls()
    answer(world.fake, promotion(c_fail))
    rc, _, _ = run_cli(world.home, capsys, "--lead", "--retry-held")

    sent = world.fake.stdin_of_all_calls()[len(before):]
    assert rc == 0
    assert world.fake.call_count() == calls + 1, "--retry-held reviews the failed candidate"
    assert c_fail in sent and c_local not in sent, "--retry-held does not send the local hold"
    assert staged_status(world.home, c_fail) == "promoted"
    assert staged_status(world.home, c_local) == "held" and reason_of(world.home, c_local) == "local_environment"


@pytest.mark.feature
def test_mem_staging_lists_held_candidates_with_their_reason_in_text_and_json(world, capsys):
    from blast.cli import main

    c1 = stage(world, "x_c1", HOLD_SUMMARY)
    answer(world.fake, hold_local(c1))
    run_cli(world.home, capsys, "--lead")
    capsys.readouterr()

    base_argv = ["--home", str(world.home), "--project", PROJECT, "mem", "staging", "--status", "held"]
    assert main([*base_argv]) == 0
    text = capsys.readouterr().out
    assert c1 in text and "local_environment" in text, text

    assert main([*base_argv, "--json"]) == 0
    rows = json.loads(capsys.readouterr().out)
    matches = [r for r in rows if r["id"] == c1]
    assert matches, rows
    row = matches[0]
    assert row["status"] == "held"
    assert "local_environment" in json.dumps(row), row


@pytest.mark.feature
def test_a_crash_while_applying_a_batch_with_a_hold_is_replayed_to_the_same_result_without_a_model_call(
        world, capsys, monkeypatch):
    from blast import BlastEngine
    c_hold = stage(world, "x_hold", HOLD_SUMMARY)
    c_ok = stage(world, "x_ok", "Redis runs on port 6380 in this repo.")
    answer(world.fake, hold_local(c_hold), promotion(c_ok))
    real = BlastEngine.push_memory
    crashed = []

    class Crash(BaseException):
        pass

    def crash_once(self, *a, **kw):
        if not crashed:
            crashed.append(True)
            raise Crash()
        return real(self, *a, **kw)

    monkeypatch.setattr(BlastEngine, "push_memory", crash_once)
    with pytest.raises(Crash):
        run_cli(world.home, capsys, "--lead")
    assert world.fake.call_count() == 1

    monkeypatch.setattr(BlastEngine, "push_memory", real)
    rc, _, _ = run_cli(world.home, capsys, "--lead")

    assert rc == 0
    assert world.fake.call_count() == 1, "replaying the logged decisions calls no model"
    assert staged_status(world.home, c_hold) == "held" and reason_of(world.home, c_hold) == "local_environment"
    assert c_hold not in official_ids(world.home)
    assert staged_status(world.home, c_ok) == "promoted"
    assert [r["id"] for r in official_rows(world.home)].count(c_ok) == 1, "exactly one official memory"


@pytest.mark.feature
def test_the_audit_log_keeps_each_changes_and_each_hold_for_a_later_human_check(world, capsys):
    c_ok = stage(world, "x_ok", "Redis runs on port 6380 in this repo.")
    c_hold = stage(world, "x_hold", HOLD_SUMMARY)
    answer(world.fake, promotion(c_ok), hold_local(c_hold))

    run_cli(world.home, capsys, "--lead")

    decisions = [d for r in audit_log(world.home) for d in (r.get("decisions") or [])]
    promos = [d for d in decisions if c_ok in d.get("ids", [])]
    assert promos and promos[0].get("changes") == CHANGES, decisions
    holds = [d for d in decisions if c_hold in d.get("ids", [])]
    assert holds, decisions
    assert holds[0].get("action") == "hold" and holds[0].get("reason_code") == "local_environment", holds
    assert holds[0].get("evidence"), "the hold keeps its quote"


@pytest.mark.feature
def test_a_credential_in_changes_is_in_neither_the_log_nor_the_official_memory(world, capsys):
    set_env(world.home, PROJECT, "SERVICE_TOKEN", ENV_TOKEN)
    c1 = stage(world, "x_c1", "Redis runs on port 6380 in this repo.")
    leaky = promotion(c1, changes=f"Later tasks must use key {FAKE_KEY} and token {ENV_TOKEN} for Redis.")
    answer(world.fake, leaky)

    run_cli(world.home, capsys, "--lead")

    for path in [world.home / "events.jsonl", staging_dir(world.home) / "audit.jsonl"]:
        text = path.read_text() if path.exists() else ""
        assert FAKE_KEY not in text, path
        assert ENV_TOKEN not in text, path
    assert FAKE_KEY not in json.dumps(official_rows(world.home)), "no key in formal memory"
    assert ENV_TOKEN not in json.dumps(official_rows(world.home)), "no env value in formal memory"


# -- the watcher: a held candidate is not sent again automatically ------------------------------------

class FakeClock:
    def __init__(self, start):
        self.now = float(start)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def watch_world(audit_home, fake_claude, tmp_path):  # noqa: F811
    repo, _ = make_repo(tmp_path / "repo")
    eng = bound_engine(audit_home, FakeEmbedder())
    add_root(audit_home, PROJECT, str(repo))
    return SimpleNamespace(home=audit_home, repo=repo, fake=fake_claude, engine=eng, clock=FakeClock(time.time()))


@pytest.mark.feature
def test_the_watcher_and_retry_held_do_not_send_a_local_hold_again(watch_world, capsys):
    w = watch_world
    w.engine.declare_task("t9", title="t9", goal="g")
    w.engine.resolve_task("t9", summary="Done.")
    c1 = seed(w.home, "x_c1", HOLD_SUMMARY, cwd=w.repo, task="t9", role="explorer", ended=w.clock(),
              user=USER_1)
    answer(w.fake, hold_local(c1))
    need("blast.memory.audit_watch", "AuditWatcher")(w.home, clock=w.clock).scan()  # too early: nothing runs
    w.clock.advance(11 * MIN)
    need("blast.memory.audit_watch", "AuditWatcher")(w.home, clock=w.clock).scan()
    assert staged_status(w.home, c1) == "held" and reason_of(w.home, c1) == "local_environment"
    calls = w.fake.call_count()
    assert calls == 1

    w.clock.advance(DAY)
    need("blast.memory.audit_watch", "AuditWatcher")(w.home, clock=w.clock).scan()
    assert w.fake.call_count() == calls, "the watcher does not review a local hold"

    rc, _, _ = run_cli(w.home, capsys, "--task", "t9", "--retry-held")
    assert rc == 0
    assert w.fake.call_count() == calls, "--retry-held does not review a local hold"
    assert staged_status(w.home, c1) == "held" and reason_of(w.home, c1) == "local_environment"
