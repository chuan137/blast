"""BoardSource: when a task's board becomes a unit, what the unit holds, and that nothing is written
but the pipeline's own ledger. Boards are written record by record with the injected clock's times."""
import hashlib
import json

import pytest
import yaml

from blast.pipeline import FunctionEngine, StagedPipeline, build_source
from blast.pipeline.board_source import MAX_RECORDS
from blast.setup.projects import init_project, set_env
from blast.setup.settings import write_settings

FORM = {"schema_version": 2, "fields": {
    "input": [{"name": "records", "type": "record", "from": "source", "required": True}],
    "output": [{"name": "memo", "type": "text", "required": True}]}}
SKILL = {"name": "watch", "source": {"kind": "board"}, "sink": {"kind": "jsonl"},
         "trigger": {"debounce": "5s", "cooldown": "3m", "sweep": "10m", "urgent": "builtin:board_urgent"},
         "stages": [{"name": "main", "kind": "llm", "engine": "claude:haiku", "prompt": "main.md", "form": FORM}]}


class Clock:
    t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def home(tmp_path):
    skill = tmp_path / "home" / "pipelines" / "watch"
    skill.mkdir(parents=True)
    (skill / "pipeline.yaml").write_text(yaml.safe_dump(SKILL, sort_keys=False))
    (skill / "main.md").write_text("Note what happened.")
    (tmp_path / "repo").mkdir()
    init_project(tmp_path / "home", "p", roots=[str(tmp_path / "repo")])
    return tmp_path / "home"


class Board:
    def __init__(self, home, task, clock, run="running"):
        self.dir = home / "projects" / "p" / "tasks" / task
        self.dir.mkdir(parents=True)
        self.task, self.clock, self.n = task, clock, 0
        write_settings(home / "projects" / "p", task, {"run": run})
        self.add("TASK_CREATED", title="Title " + task, goal="Goal", constraints=["c1"])

    def add(self, action="CHECKPOINT", kind="msg", **fields):
        self.n += 1
        rec = {"id": f"{self.task}.{self.n}", "task": self.task, "kind": kind, "action": action,
               "timestamp": self.clock(), **fields}
        with open(self.dir / "board.jsonl", "a") as f:
            f.write(json.dumps(rec) + "\n")
        return rec["id"]


def build(home, clock, answer=None, **options):
    engine = FunctionEngine(answer or (lambda system, prompt: '{"memo": "seen"}'))
    pipe = StagedPipeline("watch", home=home, engines={"main": engine}, clock=clock)
    return pipe, build_source("board", pipeline=pipe, **options)


def saved(pipe, uid):
    return pipe.ledger.load(uid, "input")["source"]


def ids(pipe, uid):
    return [r["id"] for r in saved(pipe, uid)["records"]]


def at(clock, source, t):
    clock.t = t
    return source.poll()


def test_history_is_skipped_and_a_later_task_starts_at_the_beginning(home, clock):
    old = Board(home, "t1", clock)
    pipe, source = build(home, clock)
    clock.t = 1001
    assert source.poll() == []
    clock.t = 1010
    old.add()
    Board(home, "t2", clock)
    first = at(clock, source, 1020)
    assert [ids(pipe, u) for u in first] == [["t1.2"], ["t2.1"]]
    assert pipe.ledger.units[first[0]].window == (2, 2) and pipe.ledger.units[first[0]].stream == "p/t1"


def test_from_start_replays_history(home, clock):
    Board(home, "t1", clock)
    pipe, source = build(home, clock)
    clock.t = 1100
    assert source.poll() == []
    pipe, source = build(home, clock, from_start=True)
    [uid] = source.poll()
    assert ids(pipe, uid) == ["t1.1"]
    assert source.poll() == []


def test_debounce_keeps_records_in_one_window_and_later_ones_go_to_the_next(home, clock):
    pipe, source = build(home, clock)
    source.poll()
    clock.t = 1001
    board = Board(home, "t1", clock)
    assert at(clock, source, 1004) == []
    board.add()
    assert at(clock, source, 1008.9) == []
    [first] = at(clock, source, 1009)
    assert ids(pipe, first) == ["t1.1", "t1.2"]
    board.add()
    assert at(clock, source, 1100) == []  # the first unit has not ended
    assert pipe.run() == 1
    assert at(clock, source, 1279.9) == []  # cooldown after its end
    [second] = at(clock, source, 1280)
    assert ids(pipe, second) == ["t1.3"] and pipe.ledger.units[second].window == (3, 3)


def test_steady_activity_is_due_one_cooldown_after_the_first_unread_record(home, clock):
    pipe, source = build(home, clock)
    source.poll()
    clock.t = 1001
    board = Board(home, "t1", clock)
    sealed = []
    while not sealed:
        clock.t += 4
        board.add()
        sealed = source.poll()
    assert clock.t == 1181


@pytest.mark.parametrize("record", ["blocked", "waiting"])
def test_an_urgent_record_overtakes_debounce_and_cooldown(home, clock, record):
    pipe, source = build(home, clock)
    source.poll()
    clock.t = 1001
    board = Board(home, "t1", clock)
    at(clock, source, 1010)
    pipe.run()
    clock.t = 1011
    board.add()
    assert source.poll() == []
    if record == "blocked":
        board.add("BLOCKED", item="a", summary={"title": "stuck"})
    else:
        board.add("ITEM", key="ask", role="human", input_prompt="Which?")
    [uid] = source.poll()
    assert saved(pipe, uid)["trigger"] == "urgent" and ids(pipe, uid) == ["t1.2", "t1.3"]


def test_stalled_once_per_last_record_and_the_position_does_not_move(home, clock):
    pipe, source = build(home, clock)
    source.poll()
    clock.t = 1001
    board = Board(home, "t1", clock)
    Board(home, "t2", clock, run="draft")
    clock.t = 1001 + 1800
    assert source.sweep() == []
    clock.t += 1
    [uid] = source.sweep()
    unit = pipe.ledger.units[uid]
    assert unit.trigger_key == "stalled:t1.1" and unit.window is None and saved(pipe, uid)["trigger"] == "stalled"
    assert source.sweep() == [] and pipe.ledger.watermark(None, "p/t1") is None
    pipe.run()
    clock.t += 200
    assert [ids(pipe, u) for u in source.poll()] == [["t1.1"], ["t2.1"]]
    board.add()
    clock.t += 1801
    assert [pipe.ledger.units[u].trigger_key for u in source.sweep()] == ["stalled:t1.2"]


def test_a_task_waiting_for_a_person_is_not_stalled(home, clock):
    pipe, source = build(home, clock)
    board = Board(home, "t1", clock)
    board.add("ITEM", key="ask", role="human", input_prompt="Which?")
    clock.t += 4000
    assert source.sweep() == []


def test_a_restart_between_dirty_sealed_and_done_loses_and_repeats_nothing(home, clock):
    build(home, clock)[1].poll()
    clock.t = 1001
    Board(home, "t1", clock)
    assert build(home, clock)[1].poll() == []  # dirty
    clock.t = 1010
    [uid] = build(home, clock)[1].poll()
    pipe, source = build(home, clock)  # sealed, not run
    assert source.poll() == [] and pipe.run() == 1
    assert pipe.ledger.units[uid].state == "done"
    pipe, source = build(home, clock)
    clock.t = 5000
    assert source.poll() == [] and pipe.run() == 0


def test_a_failing_unit_and_an_unreadable_board_do_not_stop_the_others(home, clock, caplog):
    def answer(system, prompt):
        return "not json" if "t1.1" in prompt else '{"memo": "seen"}'

    pipe, source = build(home, clock, answer)
    source.poll()
    clock.t = 1001
    Board(home, "t1", clock)
    Board(home, "t2", clock)
    bad = Board(home, "t3", clock)
    (bad.dir / "board.jsonl").unlink()
    (bad.dir / "board.jsonl").mkdir()
    clock.t = 1010
    first, second = source.poll()
    pipe.run()
    assert pipe.ledger.units[first].state is None and pipe.ledger.units[second].state == "done"
    assert "p/t3" in caplog.text
    (bad.dir / "board.jsonl").rmdir()  # conftest replays every board it finds


def test_credentials_are_blanked_and_the_size_is_bounded(home, clock):
    set_env(home, "p", "API_TOKEN", "plain-secret-value-123456")
    pipe, source = build(home, clock)
    source.poll()
    clock.t = 1001
    board = Board(home, "t1", clock)
    board.add(summary={"title": "key ghp_" + "a1B2" * 10, "points": ["plain-secret-value-123456"]})
    for _ in range(40):
        board.add(summary={"title": "x" * 3000})
    board.add(summary={"title": "y" * 9000})
    clock.t = 1010
    [uid] = source.poll()
    source_ = saved(pipe, uid)
    assert len(json.dumps(source_["records"])) < MAX_RECORDS + 1000
    assert source_["records"][-1]["id"] == "t1.43"
    assert any("older records left out: t1.1 to" in n for n in source_["cut"])
    assert any("shortened" in n and "t1.43" in n for n in source_["cut"])
    assert source_["project"] == "p" and source_["task"] == "t1" and source_["goal"] == "Goal"
    assert source_["cwd"] == str((home.parent / "repo").resolve())

    clock.t = 2000
    board.add(summary={"title": "key ghp_" + "a1B2" * 10, "points": ["plain-secret-value-123456"]})
    pipe.run()
    clock.t = 3000
    [uid] = source.poll()
    text = json.dumps(saved(pipe, uid))
    assert "[REDACTED]" in text and "ghp_" not in text and "plain-secret" not in text


def test_the_worktree_is_the_cwd_when_it_exists(home, clock):
    tree = home.parent / "repo" / ".worktrees" / "t1"
    tree.mkdir(parents=True)
    pipe, source = build(home, clock, from_start=True)
    Board(home, "t1", clock)
    clock.t += 10
    [uid] = source.poll()
    assert saved(pipe, uid)["cwd"] == str(tree.resolve())


def test_board_and_buddy_files_are_left_as_they_were(home, clock):
    board = Board(home, "t1", clock)
    (board.dir / "buddy.jsonl").write_text('{"id": "b1", "board_seq": 1}\n')
    (home / "projects" / "p" / "buddy_state.json").write_text('{"gate_seq": {"t1": 1}}')

    def files():
        root = home / "projects"
        return {str(f.relative_to(root)): hashlib.sha256(f.read_bytes()).hexdigest()
                for f in root.rglob("*") if f.is_file()}

    before = files()
    pipe, source = build(home, clock, from_start=True)
    clock.t += 4000
    assert len(source.tick()) == 2
    pipe.run()
    assert files() == before


def test_an_unregistered_source_kind_is_refused():
    with pytest.raises(ValueError, match="registered: board, bus"):
        build_source("git")
