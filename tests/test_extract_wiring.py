"""Both extractors run side by side: the old one's turns carry extractor=turns, the text-stream one's
extractor=textstream and no `steps`; the pipeline reads either."""
import json
from pathlib import Path

from blast.bus import LocalBus
from blast.extract import Extractor
from blast.pipeline.stages import render_turn
from test_textstream import Log, asst, result, user


def _turns(bus):
    return [e.data for e in bus.read("extract")[0] if e.type == "turn.extracted"]


def _marked(m):  # Claude Code puts a cache breakpoint on the last block of a main-loop request
    return {**m, "content": [*m["content"][:-1], {**m["content"][-1], "cache_control": {"type": "ephemeral"}}]}


def _log(tmp_path):
    log = Log(tmp_path)
    log.call([_marked(user("fix the bug"))], tool=("t1", "Bash", {"command": "ls"}), stop="tool_use")
    log.call([user("fix the bug"), asst("ok"), _marked(result("t1"))], reply="fixed")
    return log


def test_replay_publishes_both_kinds_of_turn(tmp_path):
    log = _log(tmp_path)
    bus = LocalBus(tmp_path / "bus")
    ex = Extractor(bus, session_id="run", project="p", cwd="/w", agent="claude", task="t7", item="fix")
    ex.replay(log.path)
    by = {t["extractor"]: t for t in _turns(bus)}
    assert set(by) == {"turns", "textstream"}
    assert "steps" in by["turns"] and "steps" not in by["textstream"]
    assert by["textstream"]["user"] == "fix the bug" and by["textstream"]["run_id"] == "run"
    assert (by["textstream"]["project"], by["textstream"]["cwd"], by["textstream"]["agent"]) == ("p", "/w", "claude")
    assert (by["turns"]["task"], by["turns"]["item"]) == ("t7", "fix")
    assert (by["textstream"]["task"], by["textstream"]["item"]) == ("t7", "fix")


def test_default_capture_publishes_textstream_without_retaining_raw_log(tmp_path):
    log = _log(tmp_path)
    bus = LocalBus(tmp_path / "bus")
    ex = Extractor(bus, session_id="run", agent="claude")
    for line in log.path.read_text().splitlines():
        data = json.loads(line)["data"]
        ex.capture(method="POST", path=data["path"], status=data["status"],
                   request=json.dumps(data["request"]).encode(), response=data["raw_sse"].encode(),
                   started=data.get("started"), ended=data.get("ended"))
    assert ex.log_path is None
    assert ex._capture_dir is not None
    capture_dir = Path(ex._capture_dir.name)
    assert (capture_dir / "capture.jsonl").is_file()

    ex.close()
    ex.close()

    by = {t["extractor"]: t for t in _turns(bus)}
    assert set(by) == {"turns", "textstream"}
    assert by["textstream"]["user"] == "fix the bug" and by["textstream"]["transcript"].endswith("fixed")
    assert ex.published_textstream == 1
    assert not capture_dir.exists()


def test_textstream_can_be_disabled_and_is_off_for_other_agents(tmp_path):
    log = _log(tmp_path)
    for i, kw in enumerate(({"textstream": False}, {"agent": "codex"})):
        bus = LocalBus(tmp_path / f"bus{i}")
        Extractor(bus, session_id="run", **{"agent": "claude", **kw}).replay(log.path)
        assert {t["extractor"] for t in _turns(bus)} == {"turns"}


def test_closing_twice_does_not_publish_the_new_turns_twice(tmp_path):
    log = _log(tmp_path)
    bus = LocalBus(tmp_path / "bus")
    ex = Extractor(bus, session_id="run", agent="claude", log_path=log.path, textstream=True)
    ex.close()
    ex.close()
    assert [t["extractor"] for t in _turns(bus)] == ["textstream"]
    assert log.path.is_file()


def test_render_turn_reads_new_and_old_turns_alike(tmp_path):
    log = _log(tmp_path)
    bus = LocalBus(tmp_path / "bus")
    Extractor(bus, session_id="run", agent="claude", textstream=True).replay(log.path)
    new, old = (next(t for t in _turns(bus) if t["extractor"] == k) for k in ("textstream", "turns"))
    a, b = render_turn(new, 5000), render_turn(old, 5000)  # the transcripts differ by design (reply text vs the full step log)
    assert a.split("<transcript>")[0] == b.split("<transcript>")[0] and "<user_request>\nfix the bug" in a
    assert a.endswith("fixed\n</transcript>") and "steps" not in new


# -- review fix 1: the gate reads one extractor only ---------------------------------------------

def _gated(tmp_path, **kw):
    from blast.pipeline import FunctionEngine, Gate, JsonlSink, Pipeline, Writer
    log = _log(tmp_path)
    bus = LocalBus(tmp_path / "bus")
    Extractor(bus, session_id="run", agent="claude", textstream=True).replay(log.path)
    seen = []

    def gate(system, prompt):
        seen.append(prompt)
        return '{"keep": false, "reason": "test"}'
    pipe = Pipeline(bus, Gate(FunctionEngine(gate, name="g")), Writer(FunctionEngine(lambda s, p: "{}", name="w")),
                    JsonlSink(tmp_path / "out.jsonl"), **kw)
    pipe.run(since=0, timeout=0.2)
    return seen, pipe


def test_gate_sees_each_prompt_once_when_both_extractors_replay(tmp_path):
    seen, pipe = _gated(tmp_path)
    assert pipe.stats["turns"] == 1 and len(seen) == 1 and "fix the bug" in seen[0]
    assert "TOOL_CALL" not in seen[0] and seen[0].endswith("fixed\n</transcript>")


def test_gate_can_be_switched_to_the_legacy_turns(tmp_path):
    seen, pipe = _gated(tmp_path, extractors=("turns",))
    assert pipe.stats["turns"] == 1 and "TOOL_CALL" in seen[0]


def test_render_turn_says_a_subagent_request_was_written_by_the_parent():
    base = {"agent": "claude", "user": "dig into it", "transcript": "report"}
    sub = render_turn({**base, "source": "subagent", "parent_task": True}, 5000)
    main = render_turn({**base, "source": "main", "parent_task": False}, 5000)
    line = "the request below was written by the parent agent, not typed by the user"
    assert line in sub and sub.index(line) < sub.index("<user_request>") and line not in main
    assert render_turn(base, 5000) == main  # turns of the old extractor carry no source: rendered as before
    assert sub.replace("\n" + line, "") == main


def test_parent_line_needs_parent_task_not_just_the_subagent_label():
    base = {"agent": "claude", "user": "Yes", "transcript": "t", "source": "subagent"}
    line = "written by the parent agent"
    assert line not in render_turn({**base, "parent_task": False}, 5000)  # a later message in a subagent conversation
    assert line not in render_turn(base, 5000)  # label alone, no verified task
    assert line in render_turn({**base, "parent_task": True}, 5000)


def test_gate_reads_textstream_turns_by_default_but_keeps_other_agents_on_the_old_extractor():
    from blast.cli import build_parser
    from blast.pipeline import Pipeline
    assert build_parser().parse_args(["learn", "run"]).gate_extractor == "textstream"
    wants = Pipeline.wants
    pipe = type("P", (), {"extractors": ("textstream",)})()
    assert wants(pipe, {"extractor": "textstream", "agent": "claude"})
    assert not wants(pipe, {"agent": "claude"}) and not wants(pipe, {"extractor": "turns", "agent": None})  # claude's old turns: shadow only
    assert wants(pipe, {"extractor": "turns", "agent": "codex"})  # no text stream for Codex: its turns still feed the gate
    assert not wants(type("P", (), {"extractors": ("turns",)})(), {"extractor": "textstream", "agent": "claude"})
