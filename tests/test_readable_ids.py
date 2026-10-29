"""Readable ids (t_20094df9).

Every topic has a per-project number: new topics are declared as t1, t2, ...; a topic
declared under an old t_<8hex> (or hand-written) id gets its number from an append-only
NUMBER_TOPICS record, written under the board lock by the first write that sees it
unnumbered (or by `blast bb number`). Entries of a numbered topic are t<N>.<seq>; old
b_ ids stay valid, and t<N>.<k> also names the k-th entry of an old topic. Nothing is
ever rewritten, and boards mixing old and new ids replay and resolve the same way."""
import json
import multiprocessing as mp

import pytest

from blast.cli import main, owed_by_transcript
from blast.core import TopicExistsError, new_topic_id
from blast.core.common import entry_seq, fold_topic_numbers, match_topic, next_entry_id
from blast.dashboard import extend_budget, replay_blackboard
from fakes import FakeEmbedder, bound_engine

ctx = mp.get_context("spawn")

OLD_TOPIC = "t_0ld0ld01"
OLD_TOPIC2 = "t_0ld0ld02"
OLD_RECORDS = [
    {"entry_id": "b_decl0001", "topic": OLD_TOPIC, "action": "DECLARE_TOPIC", "title": "Legacy cache topic",
     "target": "keep working", "budget_max_turns": 4, "status": "EXPLORING", "summary": "Declare", "timestamp": 1.0},
    {"entry_id": "b_prop0001", "topic": OLD_TOPIC, "action": "PROPOSE", "turn": 1, "summary": "Old proposal",
     "links": [], "refs": ["refs/b_prop0001.md"], "timestamp": 2.0},
    {"entry_id": "b_deci0001", "topic": OLD_TOPIC, "action": "DECIDER_CHECK", "verdict": "CONTINUE", "turn": 1,
     "summary": "go on", "refs": [], "timestamp": 3.0},
]
# Declared later in the file but with an earlier clock: the file order decides the number.
OLD_TOPIC2_DECLARE = {"entry_id": "b_decl0002", "topic": OLD_TOPIC2, "action": "DECLARE_TOPIC",
                      "title": "Second legacy topic", "budget_max_turns": 3, "status": "EXPLORING",
                      "summary": "Declare", "timestamp": 0.5}


def _numbering_records(path):
    return [r for r in map(json.loads, path.read_text().splitlines()) if r.get("action") == "NUMBER_TOPICS"]


@pytest.fixture
def engine(tmp_path):
    return bound_engine(str(tmp_path), embedder=FakeEmbedder())


@pytest.fixture
def mixed(engine):
    """A board written before readable ids: one old topic, three b_ entries, one refs/ file."""
    raw = "".join(json.dumps(r) + "\n" for r in OLD_RECORDS)
    engine.blackboard_file.write_text(raw)
    (engine.refs_dir / "b_prop0001.md").write_text("old attachment\n")
    return raw


@pytest.fixture
def mixed2(engine, mixed):
    """The mixed board plus a second old topic declared after the first."""
    raw = mixed + json.dumps(OLD_TOPIC2_DECLARE) + "\n"
    engine.blackboard_file.write_text(raw)
    return raw


# --------------------------------------------------------------------------- pure helpers

def test_new_topic_id_numbers_past_the_highest_number_in_use():
    assert new_topic_id([]) == "t1"
    assert new_topic_id([1, 7]) == "t8"


def test_entry_seq_parses_only_this_topics_ids():
    assert entry_seq("t3", "t3.12") == 12
    assert entry_seq("t3", "t31.2") is None
    assert entry_seq("t3", "b_12345678") is None
    assert entry_seq("t_0ld0ld01", "t_0ld0ld01.3") == 3


def test_next_entry_id_counts_every_prior_entry():
    assert next_entry_id("t1", []) == "t1.0"
    old = [{"entry_id": "b_1"}, {"entry_id": "b_2"}]
    assert next_entry_id(OLD_TOPIC, old) == f"{OLD_TOPIC}.2"
    assert next_entry_id(OLD_TOPIC, old, number=4) == "t4.2"  # a numbered old topic writes t<N>.<seq>
    assert next_entry_id("t1", [{"entry_id": "t1.0"}, {"entry_id": "t1.5"}]) == "t1.6"  # never reuses
    assert next_entry_id(OLD_TOPIC, [{"entry_id": f"{OLD_TOPIC}.4"}], number=2) == "t2.5"


def test_fold_topic_numbers_orders_by_declaration_position():
    recs = [OLD_RECORDS[0], OLD_TOPIC2_DECLARE,
            {"entry_id": "t5.0", "topic": "t5", "action": "DECLARE_TOPIC"},
            {"entry_id": "x", "topic": "hand", "action": "DECLARE_TOPIC", "number": 6}]
    numbers, pending = fold_topic_numbers(recs)
    assert numbers == {"t5": 5, "hand": 6} and pending == [OLD_TOPIC, OLD_TOPIC2]
    recs.append({"action": "NUMBER_TOPICS", "numbers": {OLD_TOPIC: 7, OLD_TOPIC2: 8}})
    recs.append({"action": "NUMBER_TOPICS", "numbers": {OLD_TOPIC: 9, "t5": 7}})  # first claim wins
    numbers, pending = fold_topic_numbers(recs)
    assert numbers == {"t5": 5, "hand": 6, OLD_TOPIC: 7, OLD_TOPIC2: 8} and pending == []


def test_match_topic_rules():
    topics = {OLD_TOPIC: {"title": "Rename topics", "number": 1}, "t2": {"title": "Rename jobs", "number": 2},
              "tags": {"title": "Tag filters", "number": 3}, OLD_TOPIC2: {"title": "Unnumbered", "number": None}}
    for q in (OLD_TOPIC, "t1", "1", "#1", " #1 "):
        assert match_topic(q, topics) == OLD_TOPIC, q
    assert match_topic("tags", topics) == "tags" and match_topic("#3", topics) == "tags"
    assert match_topic("JOBS", topics) == "t2"
    with pytest.raises(LookupError) as exc:
        match_topic("rename", topics)
    msg = str(exc.value)
    assert "2 topics match" in msg and "t1 'Rename topics'" in msg and "t2 'Rename jobs'" in msg
    with pytest.raises(KeyError):
        match_topic("#9", topics)


# --------------------------------------------------------------------------- engine: new topics

def test_new_topic_entries_are_gapless_across_every_kind(engine):
    assert engine.declare_topic(None, title="Cache policy", budget_max_turns=1) == "t1.0"
    assert engine.record_turn("t1", "PROPOSE", "LRU") == "t1.1"
    assert engine.decide_turn("t1", "CONTINUE", "more") == "t1.2"  # forced STOP by budget
    assert engine.extend_topic_budget("t1", 1, author="human") == "t1.3"
    assert engine.checkpoint_topic("t1", "so far") == "t1.4"
    assert engine.resolve_topic("t1", "done") == "t1.5"
    assert engine.declare_topic(None, title="Second") == "t2.0"
    assert engine.get_blackboard_state("t2")["number"] == 2
    assert _numbering_records(engine.blackboard_file) == []  # nothing needed an alias


def test_hand_written_topic_ids_get_a_number_in_their_declaration(engine):
    eid = engine.declare_topic("t_alpha1", title="Old style")
    assert eid == "t1.0"
    assert engine.get_blackboard_state("t_alpha1")["number"] == 1
    assert engine.declare_topic("t_alpha1", title="x", exist_ok=True) == eid
    with pytest.raises(TopicExistsError):
        engine.declare_topic("t_alpha1", title="x")
    assert engine.declare_topic(None, title="next") == "t2.0"


@pytest.mark.parametrize("bad", ["a.b", "x:y", "a/b", "12", "#3", " ", "t 1"])
def test_hand_written_topic_ids_are_validated(engine, bad):
    with pytest.raises(ValueError):
        engine.declare_topic(bad, title="bad")


def test_explicit_entry_id_collision_is_refused(engine):
    engine.declare_topic("t1", title="x")
    with pytest.raises(ValueError, match="already exists"):
        engine.record_turn("t1", "PROPOSE", "dup", entry_id="t1.0")


# --------------------------------------------------------------------------- engine: numbering old topics

def test_old_topics_have_no_number_until_a_write_records_one(engine, mixed2):
    t = engine.get_blackboard_state(OLD_TOPIC)
    assert t["number"] is None  # reads never write, and never guess a number
    with pytest.raises(LookupError):
        engine.find_topic("#1")

    assert engine.number_topics() == {OLD_TOPIC: 1, OLD_TOPIC2: 2}
    assert engine.number_topics() == {}  # idempotent: nothing left to number
    raw = engine.blackboard_file.read_text()
    assert raw.startswith(mixed2) and len(_numbering_records(engine.blackboard_file)) == 1
    for _ in range(2):  # stable across replays
        state = engine.get_blackboard_state()
        assert {k: t["number"] for k, t in state["topics"].items()} == {OLD_TOPIC: 1, OLD_TOPIC2: 2}


def test_any_write_numbers_old_topics_first(engine, mixed2):
    assert engine.checkpoint_topic(OLD_TOPIC2, "first write") == "t2.1"
    assert engine.record_turn(OLD_TOPIC, "SPIKE_RESULT", "spike") == "t1.3"  # its 4th entry
    assert engine.declare_topic(None, title="New one") == "t3.0"  # never clashes with the aliases
    assert len(_numbering_records(engine.blackboard_file)) == 1
    assert engine.blackboard_file.read_text().startswith(mixed2)


def test_hand_written_tN_id_cannot_take_an_alias_number(engine, mixed):
    engine.number_topics()  # OLD_TOPIC -> 1
    with pytest.raises(TopicExistsError, match="number 1 is already taken"):
        engine.declare_topic("t1", title="clash")
    assert engine.declare_topic("t5", title="explicit") == "t5.0"
    assert engine.declare_topic(None, title="after") == "t6.0"


def test_topics_written_by_old_code_later_get_the_next_number(engine, mixed):
    engine.declare_topic(None, title="New one")  # OLD_TOPIC -> 1, this -> t2
    with open(engine.blackboard_file, "a") as f:  # an older blast install declares t_ topic
        f.write(json.dumps(OLD_TOPIC2_DECLARE) + "\n")
    assert engine.get_blackboard_state(OLD_TOPIC2)["number"] is None
    assert engine.declare_topic(None, title="Newer") == "t4.0"  # OLD_TOPIC2 takes 3 first
    assert engine.find_topic("#3") == OLD_TOPIC2
    assert len(_numbering_records(engine.blackboard_file)) == 2


def test_mixed_board_replays_and_keeps_old_records_unchanged(engine, mixed):
    eid = engine.record_turn(OLD_TOPIC, "SPIKE_RESULT", "new spike",
                             links=[{"relation": "tests", "entry_id": "b_prop0001"}])
    assert eid == "t1.3"
    assert engine.declare_topic(None, title="Readable topic") == "t2.0"
    engine.record_turn("t2", "PROPOSE", "cite the old one", refs=["b_prop0001"])

    assert engine.blackboard_file.read_text().startswith(mixed)  # append-only

    state = engine.get_blackboard_state()
    assert set(state["topics"]) == {OLD_TOPIC, "t2"}
    old = state["topics"][OLD_TOPIC]
    assert [e["entry_id"] for e in old["entries"]] == ["b_decl0001", "b_prop0001", "b_deci0001", "t1.3"]
    assert old["current_turn"] == 2 and old["awaiting_decider"] and old["turns_used"] == 2
    assert "b_prop0001" in state["ideas"] and "t2.1" in state["ideas"]

    dash = {t["id"]: t for t in replay_blackboard(engine.blackboard_file, engine.refs_dir)["topics"]}
    assert set(dash) == {OLD_TOPIC, "t2"}
    assert (dash[OLD_TOPIC]["number"], dash["t2"]["number"]) == (1, 2)
    assert dash[OLD_TOPIC]["total_entries"] == 4 and dash["t2"]["total_entries"] == 2


def test_resolve_ref_accepts_old_new_and_alias_ids_everywhere(engine, mixed, tmp_path):
    engine.declare_topic(None, title="Readable topic")  # OLD_TOPIC -> 1, this -> t2
    engine.record_turn("t2", "PROPOSE", "new proposal")
    pid = engine.project_id

    assert engine.resolve_ref("b_prop0001")["record"]["summary"] == "Old proposal"
    assert engine.resolve_ref("t1.1")["id"] == "b_prop0001"  # k-th entry of numbered old topic
    assert engine.resolve_ref("#1.1")["id"] == "b_prop0001"
    assert engine.resolve_ref("t2.1")["record"]["summary"] == "new proposal"
    assert engine.resolve_ref("#2.1")["id"] == "t2.1"
    assert engine.resolve_ref("t2.9") is None and engine.resolve_ref("t7.0") is None
    assert engine.resolve_ref("refs/b_prop0001.md")["content"] == "old attachment\n"
    assert engine.resolve_ref(f"{pid}:t2.1")["record"]["summary"] == "new proposal"
    assert engine.resolve_ref(f"{pid}:t1.1")["id"] == "b_prop0001"
    assert engine.resolve_ref(f"{pid}:b_prop0001")["project"] == pid

    other = bound_engine(str(tmp_path), embedder=FakeEmbedder(), project="other")
    assert other.resolve_ref("t2.1") is None
    assert other.resolve_ref(f"{pid}:t2.1")["record"]["summary"] == "new proposal"
    assert other.resolve_ref(f"{pid}:#1.1")["id"] == "b_prop0001"
    assert other.resolve_ref(f"{pid}:b_prop0001")["record"]["summary"] == "Old proposal"
    assert other.resolve_ref(f"{pid}:refs/b_prop0001.md")["content"] == "old attachment\n"


def test_find_topic_by_id_number_alias_or_title(engine, mixed):
    engine.declare_topic(None, title="Rename topics to tasks")   # OLD_TOPIC -> 1, this -> t2
    engine.declare_topic(None, title="Rename the queue to jobs")  # t3
    engine.declare_topic("tags", title="Tag filters")              # number 4

    for q in (OLD_TOPIC, "t1", "1", "#1", "legacy CACHE"):
        assert engine.find_topic(q) == OLD_TOPIC, q
    for q in ("t3", "3", "#3", "queue"):
        assert engine.find_topic(q) == "t3", q
    for q in ("tags", "t4", "#4"):
        assert engine.find_topic(q) == "tags", q
    with pytest.raises(LookupError) as exc:
        engine.find_topic("rename")
    assert "t2 'Rename topics to tasks'" in str(exc.value) and "t3 'Rename the queue to jobs'" in str(exc.value)
    with pytest.raises(LookupError, match="unknown topic"):
        engine.find_topic("nothing like it")


# --------------------------------------------------------------------------- concurrency

def _extend_worker(root, project, topic, n):
    eng = bound_engine(root, embedder=FakeEmbedder(), project=project)
    for _ in range(n):
        eng.extend_topic_budget(topic, 1, author="human")


def _declare_worker(root, project, n):
    eng = bound_engine(root, embedder=FakeEmbedder(), project=project)
    for i in range(n):
        eng.declare_topic(None, title=f"topic {i}")


def _first_write_worker(root, project):
    eng = bound_engine(root, embedder=FakeEmbedder(), project=project)
    eng.extend_topic_budget(OLD_TOPIC2, 1, author="human")
    eng.declare_topic(None, title="racer")


def _run(target, args_list):
    procs = [ctx.Process(target=target, args=args) for args in args_list]
    for p in procs:
        p.start()
    for p in procs:
        p.join(timeout=60)
        assert p.exitcode == 0


def test_concurrent_writers_get_gapless_unique_numbers(engine, tmp_path):
    procs, per = 5, 8
    engine.declare_topic(None, title="shared")
    _run(_extend_worker, [(str(tmp_path), engine.project_id, "t1", per) for _ in range(procs)])
    _run(_declare_worker, [(str(tmp_path), engine.project_id, 3) for _ in range(procs)])

    state = engine.get_blackboard_state()
    ids = [e["entry_id"] for e in state["topics"]["t1"]["entries"]]
    assert ids == [f"t1.{i}" for i in range(procs * per + 1)]
    assert sorted(state["topics"], key=lambda k: int(k[1:])) == [f"t{i}" for i in range(1, procs * 3 + 2)]


def test_concurrent_first_writes_number_old_topics_once(engine, mixed2, tmp_path):
    procs = 6
    _run(_first_write_worker, [(str(tmp_path), engine.project_id) for _ in range(procs)])
    assert len(_numbering_records(engine.blackboard_file)) == 1
    state = engine.get_blackboard_state()
    numbers = sorted(t["number"] for t in state["topics"].values())
    assert numbers == list(range(1, procs + 3))  # 2 old topics + 6 new, no clash, no gap
    assert (state["topics"][OLD_TOPIC]["number"], state["topics"][OLD_TOPIC2]["number"]) == (1, 2)
    ids = [e["entry_id"] for e in state["topics"][OLD_TOPIC2]["entries"]]
    assert ids == ["b_decl0002"] + [f"t2.{i}" for i in range(1, procs + 1)]
    assert engine.blackboard_file.read_text().startswith(mixed2)


# --------------------------------------------------------------------------- CLI, hooks, dashboard

@pytest.fixture
def run(engine, capsys, monkeypatch):
    monkeypatch.delenv("BLAST_TOPIC", raising=False)
    monkeypatch.delenv("BLAST_AUTHOR", raising=False)

    def _run(*argv):
        code = main(list(argv), engine=engine)
        out = capsys.readouterr()
        return code, out.out, out.err

    return _run


def test_cli_number_command_and_listing(run, engine, mixed2):
    code, out, _ = run("bb", "ls")
    assert code == 0 and OLD_TOPIC in out and "Legacy cache topic" in out  # no number yet
    code, out, _ = run("bb", "number")
    assert code == 0 and f"t1  {OLD_TOPIC}" in out and f"t2  {OLD_TOPIC2}" in out
    code, out, _ = run("bb", "number")
    assert code == 0 and "already numbered" in out
    code, out, _ = run("bb", "ls")
    lines = out.splitlines()
    assert lines[0].startswith(f"t1  {OLD_TOPIC}") and "Legacy cache topic" in lines[0]
    assert lines[1].startswith(f"t2  {OLD_TOPIC2}") and "Second legacy topic" in lines[1]


def test_cli_declares_numbered_topics_and_finds_them(run, engine, mixed, tmp_path):
    code, out, _ = run("bb", "declare", "Readable ids", "--target", "t", "--json")
    assert code == 0 and json.loads(out)["topic"] == "t2" and json.loads(out)["entry_id"] == "t2.0"

    for query in ("t2", "#2", "2", "readable"):
        code, out, _ = run("bb", "show", query)
        assert code == 0 and out.startswith("# t2: Readable ids\n"), query
    for query in (OLD_TOPIC, "t1", "#1", "1", "legacy"):
        code, out, _ = run("bb", "show", query)
        assert code == 0 and out.startswith(f"# t1: Legacy cache topic ({OLD_TOPIC})"), query

    report = tmp_path / "r.md"
    report.write_text("evidence")
    code, out, _ = run("bb", "record", "#2", "--kind", "spike", "--summary", "measured",
                       "--link", "tests=t1.1", "--attach", str(report))
    assert code == 0 and "recorded t2.1 " in out
    rec = engine.resolve_ref("t2.1")["record"]
    assert rec["refs"] == ["refs/t2.1.md"]
    code, out, _ = run("bb", "ref", "refs/t2.1.md")
    assert code == 0 and "evidence" in out
    code, out, _ = run("bb", "decide", "2", "continue", "--summary", "next")
    assert code == 0 and "recorded t2.2 " in out
    code, out, _ = run("bb", "checkpoint", "t1", "--summary", "old topic, new entry")
    assert code == 0 and "recorded t1.3 " in out

    code, out, _ = run("bb", "ref", "t1.1")
    assert code == 0 and json.loads(out)["entry_id"] == "b_prop0001"
    code, out, _ = run("bb", "ls")
    assert f"t1  {OLD_TOPIC}" in out and "t2 " in out and "Readable ids" in out

    code, _, err = run("bb", "declare", "bad", "--topic", "a.b")
    assert code == 2 and "topic id" in err


def test_cli_ambiguous_title_lists_candidates(run, engine):
    engine.declare_topic(None, title="Rename topics")
    engine.declare_topic(None, title="Rename jobs")
    code, _, err = run("bb", "show", "rename")
    assert code == 2 and "t1 'Rename topics'" in err and "t2 'Rename jobs'" in err


def test_stop_hook_does_not_confuse_prefix_ids(engine):
    engine.declare_topic(None, title="x")
    for _ in range(11):
        engine.extend_topic_budget("t1", 1, author="human")
    eid = engine.record_turn("t1", "PROPOSE", "p")
    assert eid == "t1.12"
    assert owed_by_transcript(engine, "recorded t1.1 T1 PROPOSE ...") == []
    assert len(owed_by_transcript(engine, "recorded t1.12  T1 PROPOSE ...")) == 1
    assert len(owed_by_transcript(engine, "The worker recorded t1.12.")) == 1  # end of a sentence
    assert len(owed_by_transcript(engine, "recorded t1.12\n")) == 1
    assert owed_by_transcript(engine, "recorded t1.123 T1 ...") == []
    assert owed_by_transcript(engine, "recorded t1.12.5 T1 ...") == []  # a longer id, not t1.12


def test_tagging_an_old_topic_numbers_the_board(engine, mixed2):
    eid = engine.tag_topic(OLD_TOPIC2, add=["ids"])
    assert eid == "t2.1"  # the old topic's second entry, under its new number
    recs = _numbering_records(engine.blackboard_file)
    assert len(recs) == 1 and recs[0]["numbers"] == {OLD_TOPIC: 1, OLD_TOPIC2: 2}
    assert engine.blackboard_file.read_text().startswith(mixed2)
    assert engine.get_blackboard_state(OLD_TOPIC2)["tags"] == ["ids"]
    assert engine.resolve_ref("t2.1")["record"]["action"] == "TAG_TOPIC"


def test_a_tag_change_that_changes_nothing_writes_nothing(engine, mixed):
    before = engine.blackboard_file.read_text()
    with pytest.raises(ValueError):
        engine.tag_topic("t_nope", add=["x"])
    assert engine.tag_topic(OLD_TOPIC, remove=["absent"]) is None
    assert engine.blackboard_file.read_text() == before  # not even the planned numbering


def test_cli_tag_accepts_numbers_and_titles(run, engine, mixed):
    engine.number_topics()
    code, out, _ = run("bb", "tag", "#1", "--add", "legacy")
    assert code == 0 and "recorded t1.3 " in out
    code, out, _ = run("bb", "ls", "--tag", "legacy")
    assert code == 0 and f"t1  {OLD_TOPIC}" in out and "[legacy]" in out


def test_dashboard_actions_number_topics_and_entries_under_the_lock(engine, mixed2):
    entry = extend_budget(engine.blackboard_file, OLD_TOPIC2, 1)  # first write: numbers both
    assert entry["entry_id"] == "t2.1"
    assert len(_numbering_records(engine.blackboard_file)) == 1
    engine.declare_topic(None, title="x")
    assert extend_budget(engine.blackboard_file, "t3", 2)["entry_id"] == "t3.1"
    assert extend_budget(engine.blackboard_file, OLD_TOPIC, 1)["entry_id"] == "t1.3"
    assert engine.blackboard_file.read_text().startswith(mixed2)
    assert len(_numbering_records(engine.blackboard_file)) == 1


def _http(srv, path, body=None):
    import urllib.error
    import urllib.request

    from blast import embeddings
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(srv.url + path, data=data, method="GET" if body is None else "POST",
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def test_dashboard_search_box_matches_like_the_cli():
    """Runs the page's topicMatchesSearch in node (skipped without node)."""
    import re
    import shutil
    import subprocess

    from blast.dashboard import ui_html

    node = shutil.which("node")
    if not node:
        pytest.skip("node is not installed")
    html = ui_html().decode()
    fn = re.search(r"function topicMatchesSearch\(t, search\) \{.*?\n    \}\n", html, re.S).group(0)
    topics = [{"id": OLD_TOPIC, "number": 1, "title": "Rename topics to tasks"},
              {"id": "t2", "number": 2, "title": "Rename the queue to jobs"},
              {"id": OLD_TOPIC2, "number": None, "title": "Unnumbered legacy"}]
    script = fn + f"""
const topics = {json.dumps(topics)};
const out = {{}};
for (const q of ["1", "#1", "t1", "2", "#2", "t2", "{OLD_TOPIC}", "t_0ld", "rename", "queue jobs", "legacy", "#9"]) {{
  out[q] = topics.filter(t => topicMatchesSearch(t, q.toLowerCase())).map(t => t.id);
}}
console.log(JSON.stringify(out));
"""
    res = json.loads(subprocess.run([node, "-e", script], capture_output=True, text=True, check=True).stdout)
    assert res["1"] == res["#1"] == res["t1"] == [OLD_TOPIC]
    assert res["2"] == res["#2"] == res["t2"] == ["t2"]
    assert res[OLD_TOPIC] == [OLD_TOPIC] and res["t_0ld"] == [OLD_TOPIC, OLD_TOPIC2]
    assert res["rename"] == [OLD_TOPIC, "t2"] and res["queue jobs"] == ["t2"]
    assert res["legacy"] == [OLD_TOPIC2] and res["#9"] == []


def test_dashboard_routes_find_topics_like_the_cli(start_server, engine, mixed, tmp_path):
    engine.declare_topic(None, title="Rename topics")  # OLD_TOPIC -> 1, this -> t2
    engine.declare_topic(None, title="Rename jobs")    # t3
    srv = start_server(None, home=tmp_path)
    pid = engine.project_id
    for q in (OLD_TOPIC, "t1", "1", "#1", "legacy cache"):
        code, res = _http(srv, "/api/topics/extend-budget", {"project": pid, "topic": q})
        assert code == 200 and res["entry"]["topic"] == OLD_TOPIC, (q, res)
    code, res = _http(srv, "/api/topics/extend-budget", {"project": pid, "topic": "#3"})
    assert code == 200 and res["entry"]["topic"] == "t3" and res["entry"]["entry_id"] == "t3.1"

    before = engine.blackboard_file.read_text()
    code, res = _http(srv, "/api/topics/resolve", {"project": pid, "topic": "rename"})
    assert code == 400 and "t2 'Rename topics'" in res["error"] and "t3 'Rename jobs'" in res["error"]
    code, res = _http(srv, "/api/topics/resolve", {"project": pid, "topic": "#9"})
    assert code == 404
    assert engine.blackboard_file.read_text() == before  # refusals write nothing

    code, state = _http(srv, f"/api/state?project={pid}")
    shown = {t["id"]: (t["number"], t["label"]) for t in state["topics"]}
    assert shown == {OLD_TOPIC: (1, "t1"), "t2": (2, "t2"), "t3": (3, "t3")}
