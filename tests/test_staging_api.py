"""The staging audit API the dashboard uses: lists and details, a person's promote and drop, locks, bad
input, embedder failures, crashes, an unapplied model decision, and project isolation.

Feature tests over real HTTP (the `start_server` fixture of tests/test_server.py) with a fake embedder,
a temporary home, and the fake `claude` of audit_fakes: no paid model runs.

Interface the implementer builds against (choices made in this file):
  GET  /api/memories/staging?project=P[&status=S][&task=T]  -> {project, counts, candidates}
  GET  /api/memories/staging/item?project=P&id=C            -> {candidate, audits}
  POST /api/memories/staging/promote?project=P   body {id, status, summary, category, index_line}
  POST /api/memories/staging/drop?project=P      body {id, status, reason}
  - a human promote writes the official memory under the candidate id, author "human", no via: audit;
  - a human write is one audit.jsonl line with trigger "human";
  - an unapplied planned batch in the log is replayed by run_audit: a decision a person made since wins.
"""
import contextlib
import fcntl
import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from types import SimpleNamespace

import pytest

from audit_fakes import FAKE_KEY, PROJECT, audit_home, audit_log, fake_claude, make_repo  # noqa: F401
from audit_fakes import official_rows, staged_status, staging_dir, turn
from blast import embeddings
from blast.memory import index
from blast.memory.memory import MAX_SUMMARY_CHARS
from blast.memory.staging import StagingStore
from blast.memory.staging_audit import run_audit
from blast.pipeline import Memory
from blast.pipeline.stages import StagingSink
from fakes import BrokenEmbedder, FakeEmbedder, bound_engine

pytestmark = pytest.mark.feature

OTHER = "other"
CATEGORY = "constraint"
SUMMARY = "Redis runs on port 6380 in this repo."
INDEX = "- Redis listens on port 6380 in this repo"
USER = "Remember: redis runs on port 6380 in this repo"
DOC = "Redis runs on port 6380 in this repo."  # the line the repo's README holds (audit_fakes.make_repo)


# -- helpers ------------------------------------------------------------------------------------

def _get(srv, path):
    try:
        with embeddings._DIRECT.open(srv.url + path, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _api(srv, path, body):
    req = urllib.request.Request(srv.url + path, data=json.dumps(body).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def promote_path(project=PROJECT):
    return f"/api/memories/staging/promote?project={project}"


def drop_path(project=PROJECT):
    return f"/api/memories/staging/drop?project={project}"


def promote_body(cid, status="pending", **over):
    return {"id": cid, "status": status, "summary": SUMMARY, "category": CATEGORY, "index_line": INDEX,
            **over}


def drop_body(cid, status="pending", reason="duplicate of the code"):
    return {"id": cid, "status": status, "reason": reason}


def _read(path):
    return path.read_bytes() if path.exists() else None


def data_files(home):
    """The bytes of the candidates, the audit log and the official events: what a refused write must not touch."""
    d = staging_dir(home)
    return {"candidates": _read(d / "candidates.jsonl"), "audit": _read(d / "audit.jsonl"),
            "events": _read(home / "events.jsonl")}


def stage(world, *, project=PROJECT, task=None, category=CATEGORY, summary=SUMMARY, ended=1000.0):
    """One candidate through the real sink, as a turn of the project; returns its id."""
    time.sleep(0.005)  # distinct `created` times, so the newest-first order is a real order
    tid = f"turn-{uuid.uuid4().hex[:10]}"
    out = StagingSink(world.home).write(
        turn(tid, cwd=world.repo, task=task, role=None, ended=ended, user=USER, project=project),
        [Memory(summary, category, ["redis"], [])])
    return out[0]["id"]


def set_status(home, cid, status, project=PROJECT):
    """A decision a person (or an earlier run) made on a candidate, written through the store."""
    if status != "pending":
        StagingStore(home, project).decide(cid, status, reason="earlier decision")


def official_of(home, cid, query=SUMMARY):
    """The official memory rows under this id (a list: a duplicate shows twice)."""
    return [r for r in official_rows(home, query) if r["id"] == cid]


def drop_documented(cid, reason="the repo README already says it"):
    return {"ids": [cid], "action": "drop", "category": "observation", "summary": "", "index_line": "",
            "supersedes": [], "reason_code": "documented", "reason": reason,
            "changes": "No change: the README holds the fact.",
            "evidence": [{"kind": "doc", "ref": "docs/README.md:1", "quote": DOC}]}


def review(world, *decisions, text=None):
    """One run_audit over the lead candidates, the fake model answering with these decisions."""
    world.fake.answer(text if text is not None else json.dumps({"decisions": list(decisions)}))
    return run_audit(world.eng, lead=True)


def write_planned(home, cid, old, head, run_id="a_planned0001"):
    """A planned batch the log holds but no `applied` line follows: the model's promote, not yet written."""
    decision = {"ids": [cid], "action": "promote", "category": CATEGORY,
                "summary": "Redis listens on port 6379 here.", "index_line": "- Redis listens on port 6379 here",
                "scope": [], "changes": "Read src/app.py before changing the port.", "supersedes": [old],
                "reason_code": None,
                "evidence": [{"kind": "turn", "ref": "turn", "quote": "redis runs on port"},
                             {"kind": "search", "ref": "redis port", "quote": ""}]}
    record = {"run_id": run_id, "ts": time.time(), "state": "planned", "trigger": "manual", "project": PROJECT,
              "task": None, "outcome": "LEAD", "model": "sonnet", "repo_commit": head, "candidate_ids": [cid],
              "cost_usd": 0.0, "seconds": 0.0, "decisions": [decision], "rejected": [], "error": None,
              "candidates": [{"id": cid, "category": CATEGORY, "summary": SUMMARY, "tags": ["redis"],
                              "source": {}, "excerpt": {}}],
              "offered": {}}
    with (staging_dir(home) / "audit.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    return run_id


@contextlib.contextmanager
def audit_locked(home, project=PROJECT):
    """Another audit of this project holds audit.lock."""
    path = staging_dir(home, project) / "audit.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        yield
    finally:
        os.close(fd)


@pytest.fixture
def world(audit_home, fake_claude, tmp_path):
    """Project "test" (the one under test) and project "other", a git checkout, and an official memory
    so that the events file exists."""
    repo, head = make_repo(tmp_path / "repo")
    eng = bound_engine(audit_home, FakeEmbedder())
    bound_engine(audit_home, FakeEmbedder(), project=OTHER)
    eng.push_memory("Unrelated rule about logging.", category="observation", project_id=PROJECT)
    return SimpleNamespace(home=audit_home, repo=repo, head=head, fake=fake_claude, eng=eng)


# -- lists ----------------------------------------------------------------------------------------

def test_list_defaults_to_all_statuses_newest_first_with_counts(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    old = stage(world)
    held = stage(world)
    dropped = stage(world)
    newest = stage(world)
    set_status(world.home, held, "held")
    set_status(world.home, dropped, "dropped")

    code, res = _get(srv, f"/api/memories/staging?project={PROJECT}")

    assert code == 200 and res["project"] == PROJECT
    assert [c["id"] for c in res["candidates"]] == [newest, dropped, held, old]
    assert res["counts"].get("pending", 0) == 2
    assert res["counts"].get("held", 0) == 1 and res["counts"].get("dropped", 0) == 1
    assert res["counts"].get("promoted", 0) == 0 and res["counts"].get("merged", 0) == 0


def test_list_filters_by_status_and_counts_ignore_the_status_filter(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    pending = stage(world)
    held = stage(world)
    dropped = stage(world)
    set_status(world.home, held, "held")
    set_status(world.home, dropped, "dropped")

    code, res = _get(srv, f"/api/memories/staging?project={PROJECT}&status=held")

    assert code == 200 and [c["id"] for c in res["candidates"]] == [held]
    assert res["counts"].get("pending", 0) == 1 and res["counts"].get("held", 0) == 1
    assert res["counts"].get("dropped", 0) == 1
    code, res = _get(srv, f"/api/memories/staging?project={PROJECT}&status=all")
    assert {c["id"] for c in res["candidates"]} == {pending, held, dropped}


def test_list_filters_by_task_and_counts_follow_the_task(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    a = stage(world, task="t1")
    stage(world, task="t2")
    stage(world, task=None)

    code, res = _get(srv, f"/api/memories/staging?project={PROJECT}&task=t1")

    assert code == 200 and [c["id"] for c in res["candidates"]] == [a]
    assert res["counts"].get("pending", 0) == 1


@pytest.mark.parametrize("query", ["status=bogus", "status=PENDING", "status=rejected"])
def test_list_refuses_an_unknown_status(world, start_server, query):
    srv = start_server(FakeEmbedder("served-model"))
    stage(world)
    code, res = _get(srv, f"/api/memories/staging?project={PROJECT}&{query}")
    assert code == 400 and "error" in res


# -- detail ---------------------------------------------------------------------------------------

def test_item_gives_the_candidate_with_its_excerpt_and_source(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)

    code, res = _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={cid}")

    assert code == 200
    cand = res["candidate"]
    assert cand["id"] == cid and cand["summary"] == SUMMARY
    assert "redis runs on port" in cand["excerpt"]["user"].lower()
    assert cand["source"].get("turn_id")
    assert res["audits"] == []


def test_item_unknown_id_is_404(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    # a known id answers 200 here, so the 404 below is the route's answer, not a missing route
    assert _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={cid}")[0] == 200

    code, res = _get(srv, f"/api/memories/staging/item?project={PROJECT}&id=c_nosuchid")

    assert code == 404 and "error" in res


def test_item_lists_the_audit_entries_that_name_the_id_in_time_order(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    review(world, drop_documented(cid))
    planned = [r for r in audit_log(world.home) if r["state"] == "planned" and cid in r["candidate_ids"]]
    assert len(planned) == 1

    code, res = _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={cid}")

    assert code == 200
    audits = res["audits"]
    assert audits and [a["ts"] for a in audits] == sorted(a["ts"] for a in audits)
    mine = next(a for a in audits if a["run_id"] == planned[0]["run_id"] and a["state"] == "planned")
    assert mine["trigger"] == planned[0]["trigger"] and mine["model"] == "sonnet"
    assert mine["repo_commit"] == world.head
    decision = mine["decision"]
    assert decision["reason_code"] == "documented"
    assert decision["reason"] == "the repo README already says it"
    assert decision["changes"] == "No change: the README holds the fact."
    assert decision["evidence"][0]["ref"] == "docs/README.md:1"


def test_item_shows_the_reason_a_decision_was_refused(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    review(world, {**drop_documented(cid), "reason_code": "bogus"})

    code, res = _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={cid}")

    assert code == 200
    assert any("unknown reason_code" in json.dumps(a) for a in res["audits"])


def test_item_shows_the_error_of_a_batch_whose_answer_was_not_json(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    review(world, text="this is not json")

    code, res = _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={cid}")

    assert code == 200
    assert any(a["state"] == "error" and a.get("error") for a in res["audits"])


def test_item_skips_unreadable_log_lines(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    review(world, drop_documented(cid))
    with (staging_dir(world.home) / "audit.jsonl").open("a", encoding="utf-8") as f:
        f.write('{"run_id": "a_torn", "state": "plan\n')
        f.write("not json at all\n")

    code, res = _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={cid}")

    assert code == 200
    assert any(a["state"] == "planned" and a["decision"]["reason_code"] == "documented" for a in res["audits"])
    assert all(a.get("run_id") != "a_torn" for a in res["audits"])


# -- promote ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("before", ["pending", "held", "dropped"])
def test_promote_accepts_pending_held_and_dropped(world, start_server, before):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    set_status(world.home, cid, before)

    code, res = _api(srv, promote_path(), promote_body(cid, status=before))

    assert code == 200, res
    assert res["id"] == cid and res["status"] == "promoted"
    assert staged_status(world.home, cid) == "promoted"


def test_promote_writes_a_human_memory_under_the_candidate_id(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    cand = StagingStore(world.home, PROJECT).get(cid)

    code, res = _api(srv, promote_path(), promote_body(cid))

    assert code == 200, res
    [row] = official_of(world.home, cid)
    assert row["summary"] == SUMMARY and row["category"] == CATEGORY
    assert row["author"] == "human"
    payload = row.get("payload") or {}
    assert payload.get("via") != "audit"
    assert "dashboard" in json.dumps(payload).lower()
    assert payload.get("source") == cand["source"]
    assert payload.get("ended") == cand["ended"]
    assert row["tags"] == ["redis"]


def test_promote_rebuilds_the_index_file_with_the_new_line(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)

    code, res = _api(srv, promote_path(), promote_body(cid))

    assert code == 200, res
    text = index.path(world.home, PROJECT).read_text(encoding="utf-8")
    assert index.render(INDEX, cid) in text


@pytest.mark.parametrize("status", ["promoted", "merged"])
def test_promote_refuses_promoted_and_merged(world, start_server, status):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    set_status(world.home, cid, status)
    before = data_files(world.home)

    code, res = _api(srv, promote_path(), promote_body(cid, status=status))

    assert code == 409 and "error" in res
    assert data_files(world.home) == before
    assert official_of(world.home, cid) == []


def test_promote_with_a_body_status_that_is_not_the_current_one_is_409(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    before = data_files(world.home)

    code, res = _api(srv, promote_path(), promote_body(cid, status="held"))

    assert code == 409
    assert data_files(world.home) == before


# -- drop -----------------------------------------------------------------------------------------

@pytest.mark.parametrize("before", ["pending", "held"])
def test_drop_accepts_pending_and_held(world, start_server, before):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    set_status(world.home, cid, before)

    code, res = _api(srv, drop_path(), drop_body(cid, status=before))

    assert code == 200, res
    assert res["id"] == cid and res["status"] == "dropped"
    assert staged_status(world.home, cid) == "dropped"


@pytest.mark.parametrize("status", ["promoted", "merged", "dropped"])
def test_drop_refuses_candidates_already_decided(world, start_server, status):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    set_status(world.home, cid, status)
    before = data_files(world.home)

    code, res = _api(srv, drop_path(), drop_body(cid, status=status))

    assert code == 409 and "error" in res
    assert data_files(world.home) == before


@pytest.mark.parametrize("status", ["promoted", "merged"])
def test_promoted_and_merged_candidates_cannot_be_dropped_either(world, start_server, status):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    set_status(world.home, cid, status)

    code, _ = _api(srv, drop_path(), drop_body(cid, status=status))

    assert code == 409 and staged_status(world.home, cid) == status


def test_human_decisions_are_logged_with_trigger_human_and_shown_in_detail(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    promoted = stage(world)
    dropped = stage(world)

    assert _api(srv, promote_path(), promote_body(promoted))[0] == 200
    assert _api(srv, drop_path(), drop_body(dropped))[0] == 200

    human = [r for r in audit_log(world.home) if r.get("trigger") == "human"]
    assert any(promoted in json.dumps(r) for r in human)
    assert any(dropped in json.dumps(r) for r in human)
    code, res = _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={promoted}")
    assert code == 200 and any(a.get("trigger") == "human" for a in res["audits"])


# -- lock and concurrency ---------------------------------------------------------------------------

@pytest.mark.parametrize("route, body_of", [("promote", promote_body), ("drop", drop_body)])
def test_a_held_audit_lock_refuses_both_writes_and_changes_nothing(world, start_server, route, body_of):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    before = data_files(world.home)

    with audit_locked(world.home):
        code, res = _api(srv, f"/api/memories/staging/{route}?project={PROJECT}", body_of(cid))

    assert code == 409 and "error" in res
    assert data_files(world.home) == before
    assert staged_status(world.home, cid) == "pending"
    assert official_of(world.home, cid) == []


def test_two_concurrent_promotes_of_one_candidate_write_one_memory(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    barrier = threading.Barrier(2)
    results, errors = [], []

    def go():
        try:
            barrier.wait(5)
            results.append(_api(srv, promote_path(), promote_body(cid)))
        except Exception as e:  # reported below
            errors.append(e)

    threads = [threading.Thread(target=go) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)

    assert errors == []
    assert sorted(code for code, _ in results) == [200, 409]
    assert len(official_of(world.home, cid)) == 1
    assert staged_status(world.home, cid) == "promoted"


# -- bad input writes nothing ----------------------------------------------------------------------

BAD_PROMOTES = {
    "empty summary": {"summary": "   "},
    "summary over MAX_SUMMARY_CHARS": {"summary": "x" * (MAX_SUMMARY_CHARS + 1)},
    "unknown category": {"category": "rumour"},
    "index line over the rendered limit": {"index_line": "- " + "Redis " * 40},
    "index line drops a hyphenated identifier": {"summary": "Cluster st1-eu-de-3 runs Redis on port 6380.",
                                                 "index_line": "- Redis listens on port 6380"},
    "index line over two lines": {"index_line": "- Redis listens\n- on port 6380"},
    "no index line": {"index_line": ""},
    "credential in the summary": {"summary": f"Use key {FAKE_KEY} for Redis."},
    "credential in the index line": {"index_line": f"- Redis key {FAKE_KEY}"},
}


@pytest.mark.parametrize("over", list(BAD_PROMOTES.values()), ids=list(BAD_PROMOTES))
def test_invalid_promote_is_400_and_writes_nothing(world, start_server, over):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    before = data_files(world.home)

    code, res = _api(srv, promote_path(), promote_body(cid, **over))

    assert code == 400 and "error" in res, res
    assert data_files(world.home) == before
    assert staged_status(world.home, cid) == "pending"
    assert official_of(world.home, cid) == []


@pytest.mark.parametrize("reason", ["", "   ", None], ids=["empty", "blank", "null"])
def test_drop_without_a_reason_is_400_and_writes_nothing(world, start_server, reason):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    before = data_files(world.home)

    code, res = _api(srv, drop_path(), drop_body(cid, reason=reason))

    assert code == 400 and "error" in res
    assert data_files(world.home) == before
    assert staged_status(world.home, cid) == "pending"


def test_a_credential_in_the_drop_reason_is_redacted_before_it_is_written(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)

    code, res = _api(srv, drop_path(), drop_body(cid, reason=f"copied from a log: {FAKE_KEY}"))

    assert code == 200, res
    assert staged_status(world.home, cid) == "dropped"
    written = b"".join(v for v in data_files(world.home).values() if v)
    assert FAKE_KEY.encode() not in written
    assert FAKE_KEY not in (StagingStore(world.home, PROJECT).get(cid)["reason"] or "")


# -- embedder ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("embedder", [None, BrokenEmbedder()], ids=["no-embed", "embedding-fails"])
def test_promote_without_a_working_embedder_is_503_and_leaves_the_candidate(world, start_server, embedder):
    srv = start_server(embedder)
    cid = stage(world)
    set_status(world.home, cid, "held")

    code, res = _api(srv, promote_path(), promote_body(cid, status="held"))

    assert code == 503 and "error" in res
    assert staged_status(world.home, cid) == "held"
    assert official_of(world.home, cid) == []


def test_drop_needs_no_embedder(world, start_server):
    srv = start_server(None)
    cid = stage(world)

    code, res = _api(srv, drop_path(), drop_body(cid))

    assert code == 200 and res["status"] == "dropped"


def test_an_audit_does_not_backfill_a_promote_refused_for_lack_of_an_embedder(world, start_server):
    srv = start_server(None)
    cid = stage(world)
    assert _api(srv, promote_path(), promote_body(cid))[0] == 503

    review(world)  # the model says nothing about this candidate

    assert staged_status(world.home, cid) == "pending"
    assert official_of(world.home, cid) == []


# -- a crash in the middle of a promote --------------------------------------------------------------

def test_a_promote_that_dies_after_the_memory_is_written_is_finished_by_a_retry(world, start_server, monkeypatch):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    real_decide = StagingStore.decide

    def dies_before_the_status(self, id, status, reason=None, at=None):
        if status == "promoted":
            raise RuntimeError("process died between the memory and the status")
        return real_decide(self, id, status, reason=reason, at=at)

    with monkeypatch.context() as m:
        m.setattr(StagingStore, "decide", dies_before_the_status)
        code, _ = _api(srv, promote_path(), promote_body(cid))

    assert code != 200
    assert staged_status(world.home, cid) == "pending"
    assert len(official_of(world.home, cid)) == 1  # the memory is there already

    code, res = _api(srv, promote_path(), promote_body(cid))

    assert code == 200, res
    assert res["status"] == "promoted"
    rows = official_of(world.home, cid)
    assert len(rows) == 1 and rows[0]["author"] == "human"
    assert staged_status(world.home, cid) == "promoted"


# -- a decision a person made beats an unapplied model decision --------------------------------------

@pytest.mark.parametrize("human", ["promote", "drop"])
def test_a_human_decision_beats_an_unapplied_model_decision_on_replay(world, start_server, human):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    old = world.eng.push_memory("Old Redis rule: port 6379.", category=CATEGORY, project_id=PROJECT,
                                payload={"ended": 500.0})
    write_planned(world.home, cid, old, world.head)  # the model promoted it; the write never happened

    if human == "promote":
        code, res = _api(srv, promote_path(), promote_body(cid))
    else:
        code, res = _api(srv, drop_path(), drop_body(cid))
    assert code == 200, res

    review(world)  # the next audit replays the planned batch

    assert staged_status(world.home, cid) == ("promoted" if human == "promote" else "dropped")
    rows = official_of(world.home, cid, query="redis port")
    if human == "promote":
        assert len(rows) == 1
        assert rows[0]["summary"] == SUMMARY and rows[0]["author"] == "human"
    else:
        assert rows == []
    assert old in {r["id"] for r in world.eng.active_memory_records()}  # the old decision's supersede did not run


# -- projects are isolated ---------------------------------------------------------------------------

def test_each_project_lists_and_changes_only_its_own_candidates(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    mine = stage(world)
    theirs = stage(world, project=OTHER)

    code, res = _get(srv, f"/api/memories/staging?project={PROJECT}")
    assert code == 200 and [c["id"] for c in res["candidates"]] == [mine]
    code, res = _get(srv, f"/api/memories/staging?project={OTHER}")
    assert code == 200 and [c["id"] for c in res["candidates"]] == [theirs]

    assert _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={theirs}")[0] == 404
    assert _api(srv, promote_path(), promote_body(theirs))[0] == 404
    assert _api(srv, drop_path(), drop_body(theirs))[0] == 404
    assert staged_status(world.home, theirs, project=OTHER) == "pending"
    assert official_of(world.home, theirs) == []


def test_reads_change_no_candidate_log_or_event(world, start_server):
    srv = start_server(FakeEmbedder("served-model"))
    cid = stage(world)
    dropped = stage(world)
    review(world, drop_documented(dropped))
    set_status(world.home, cid, "held")
    before = data_files(world.home)
    assert before["audit"] is not None and before["events"] is not None

    for query in ("status=held", "status=all&task=t1", "status=pending", "status=all"):
        assert _get(srv, f"/api/memories/staging?project={PROJECT}&{query}")[0] == 200
    assert _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={cid}")[0] == 200
    assert _get(srv, f"/api/memories/staging/item?project={PROJECT}&id={dropped}")[0] == 200
    assert _get(srv, f"/api/memories/staging/item?project={PROJECT}&id=c_nosuchid")[0] == 404

    assert data_files(world.home) == before
